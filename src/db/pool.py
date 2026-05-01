from __future__ import annotations

import logging
from typing import Optional

import asyncpg

from src.config import DATABASE_URL
from src.guardrails.seed import seed_builtin_rules


async def seed_bootstrap_key(conn) -> None:
    """Create an initial admin key if proxy_keys is empty.

    Uses ADMIN_BOOTSTRAP_KEY env var if set; otherwise generates one.
    Logs the raw key to stdout ONE time — it is never stored in plaintext.
    Idempotent: does nothing if any key already exists.
    """
    import hashlib
    from src.config import ADMIN_BOOTSTRAP_KEY
    from src.auth import generate_key

    count = await conn.fetchval("SELECT COUNT(*) FROM proxy_keys")
    if count > 0:
        return

    if ADMIN_BOOTSTRAP_KEY:
        raw = ADMIN_BOOTSTRAP_KEY
        key_hash = hashlib.sha256(raw.encode()).hexdigest()
        key_prefix = raw[:12]
    else:
        raw, key_hash, key_prefix = generate_key("admin")

    await conn.execute(
        """
        INSERT INTO proxy_keys (name, key_hash, key_prefix, role, allowed_providers)
        VALUES ('Bootstrap Admin', $1, $2, 'admin', '{claude,gemini,vision}')
        ON CONFLICT (key_hash) DO NOTHING
        """,
        key_hash, key_prefix,
    )
    logger.warning("=" * 60)
    logger.warning("BOOTSTRAP ADMIN KEY (shown once): %s", raw)
    logger.warning("=" * 60)

logger = logging.getLogger(__name__)

_pool: Optional[asyncpg.Pool] = None

# ---------------------------------------------------------------------------
# Full schema — all 6 tables created up-front even if unused in Phase 1
# ---------------------------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS proxy_keys (
    id                 UUID          PRIMARY KEY DEFAULT gen_random_uuid(),
    name               VARCHAR(100)  NOT NULL,
    key_hash           VARCHAR(64)   UNIQUE NOT NULL,
    key_prefix         VARCHAR(12)   NOT NULL,
    role               VARCHAR(10)   NOT NULL CHECK (role IN ('admin','user')),
    allowed_providers  TEXT[]        NOT NULL DEFAULT '{claude,gemini,vision}',
    daily_char_limit   BIGINT,
    monthly_char_limit BIGINT,
    active             BOOLEAN       DEFAULT TRUE,
    expires_at         TIMESTAMPTZ,
    created_at         TIMESTAMPTZ   DEFAULT NOW(),
    updated_at         TIMESTAMPTZ   DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS request_logs (
    id                    BIGSERIAL     PRIMARY KEY,
    key_id                UUID          REFERENCES proxy_keys(id),
    model_requested       VARCHAR(20)   NOT NULL,
    provider_used         VARCHAR(20)   NOT NULL,
    prompt_chars          INTEGER       NOT NULL,
    prompt_chars_original INTEGER       NOT NULL,
    response_chars        INTEGER       NOT NULL,
    est_prompt_tokens     INTEGER       NOT NULL,
    est_response_tokens   INTEGER       NOT NULL,
    est_cost_usd          NUMERIC(10,6) NOT NULL,
    guardrail_actions     SMALLINT      DEFAULT 0,
    blocked_by_guardrail  BOOLEAN       DEFAULT FALSE,
    status_code           SMALLINT      NOT NULL,
    latency_ms            INTEGER       NOT NULL,
    error_message         TEXT,
    client_ip             INET,
    created_at            TIMESTAMPTZ   DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_logs_key_id_created   ON request_logs (key_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_provider_created ON request_logs (provider_used, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_created          ON request_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_guardrail        ON request_logs (created_at DESC) WHERE guardrail_actions > 0;

CREATE TABLE IF NOT EXISTS usage_daily (
    id                   BIGSERIAL      PRIMARY KEY,
    key_id               UUID           REFERENCES proxy_keys(id),
    provider             VARCHAR(20)    NOT NULL,
    date                 DATE           NOT NULL,
    total_prompt_chars   BIGINT         DEFAULT 0,
    total_response_chars BIGINT         DEFAULT 0,
    total_est_tokens     BIGINT         DEFAULT 0,
    total_est_cost_usd   NUMERIC(12,6)  DEFAULT 0,
    request_count        INTEGER        DEFAULT 0,
    avg_latency_ms       INTEGER,
    UNIQUE NULLS NOT DISTINCT (key_id, provider, date)
);

CREATE TABLE IF NOT EXISTS alert_rules (
    id               UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    key_id           UUID        REFERENCES proxy_keys(id),
    threshold_pct    SMALLINT    NOT NULL,
    limit_type       VARCHAR(10) NOT NULL CHECK (limit_type IN ('daily','monthly')),
    notify_method    VARCHAR(20) NOT NULL CHECK (notify_method IN ('dashboard','webhook','both')),
    webhook_url      TEXT,
    triggered_at     TIMESTAMPTZ,
    cooldown_minutes INTEGER     DEFAULT 60,
    active           BOOLEAN     DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS guardrail_rules (
    id          UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    name        VARCHAR(100) NOT NULL UNIQUE,
    category    VARCHAR(20)  NOT NULL CHECK (category IN ('secret','pii','custom_regex','injection')),
    action      VARCHAR(10)  NOT NULL CHECK (action IN ('redact','block')),
    pattern     TEXT,
    replacement VARCHAR(50)  DEFAULT '[REDACTED]',
    description TEXT,
    severity    VARCHAR(10)  NOT NULL CHECK (severity IN ('low','medium','high','critical')),
    enabled     BOOLEAN      DEFAULT TRUE,
    priority    INTEGER      DEFAULT 100,
    created_at  TIMESTAMPTZ  DEFAULT NOW(),
    updated_at  TIMESTAMPTZ  DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS guardrail_violations (
    id               BIGSERIAL    PRIMARY KEY,
    request_log_id   BIGINT       REFERENCES request_logs(id),
    rule_id          UUID         REFERENCES guardrail_rules(id),
    key_id           UUID         REFERENCES proxy_keys(id),
    action_taken     VARCHAR(10)  NOT NULL CHECK (action_taken IN ('redacted','blocked')),
    matched_text     TEXT         NOT NULL,
    match_location   VARCHAR(20)  NOT NULL,
    replacement_text VARCHAR(50),
    created_at       TIMESTAMPTZ  DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_violations_request ON guardrail_violations (request_log_id);
CREATE INDEX IF NOT EXISTS idx_violations_rule    ON guardrail_violations (rule_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_violations_created ON guardrail_violations (created_at DESC);

CREATE TABLE IF NOT EXISTS claude_accounts (
    id                UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    name              VARCHAR(100) NOT NULL,
    token_enc         TEXT         NOT NULL,
    refresh_token_enc TEXT,
    expires_at        TIMESTAMPTZ,
    token_prefix      VARCHAR(30)  NOT NULL,
    active            BOOLEAN      DEFAULT TRUE,
    created_at        TIMESTAMPTZ  DEFAULT NOW(),
    last_used_at      TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_claude_accounts_active ON claude_accounts (active, created_at DESC);

-- Agent system tables (Phase 6)
-- agent_workspaces must come before agent_runs (FK reference)
CREATE TABLE IF NOT EXISTS agent_workspaces (
    id          UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    name        TEXT        UNIQUE NOT NULL,
    description TEXT,
    state       JSONB       NOT NULL DEFAULT '{}',
    created_at  TIMESTAMPTZ DEFAULT NOW(),
    updated_at  TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS agents (
    id             UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    name           TEXT        UNIQUE NOT NULL,
    description    TEXT,
    version        TEXT        NOT NULL DEFAULT '1.0',
    model          TEXT        NOT NULL,
    system_prompt  TEXT        NOT NULL,
    tools_json     JSONB       NOT NULL DEFAULT '[]',
    max_iterations INT         NOT NULL DEFAULT 10,
    timeout_s      INT         NOT NULL DEFAULT 300,
    trigger_json   JSONB       NOT NULL DEFAULT '{}',
    source_file    TEXT,
    source_git     TEXT,
    active         BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at     TIMESTAMPTZ DEFAULT NOW(),
    updated_at     TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS agent_runs (
    id           UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id     UUID        NOT NULL REFERENCES agents(id),
    workspace_id UUID        REFERENCES agent_workspaces(id),
    status       TEXT        NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','failed','cancelled')),
    task         TEXT        NOT NULL,
    result       TEXT,
    error        TEXT,
    iterations   INT         NOT NULL DEFAULT 0,
    key_id       UUID        REFERENCES proxy_keys(id),
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ,
    created_at   TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_agent_runs_agent  ON agent_runs (agent_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_runs_status ON agent_runs (status, created_at DESC);

CREATE TABLE IF NOT EXISTS agent_run_steps (
    id          UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id      UUID        NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
    step_num    INT         NOT NULL,
    role        TEXT        NOT NULL CHECK (role IN ('assistant','tool_result')),
    content     TEXT,
    tool_name   TEXT,
    tool_input  JSONB,
    tool_output TEXT,
    created_at  TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_run_steps_run ON agent_run_steps (run_id, step_num);

-- Phase 2 migrations (idempotent)
DO $$ BEGIN
  ALTER TABLE guardrail_violations ALTER COLUMN match_location TYPE TEXT;
EXCEPTION WHEN others THEN NULL; END $$;

DO $$ BEGIN
  ALTER TABLE guardrail_rules ADD CONSTRAINT guardrail_rules_name_key UNIQUE (name);
EXCEPTION WHEN duplicate_table THEN NULL; WHEN others THEN NULL; END $$;

DO $$ BEGIN
  ALTER TABLE request_logs ALTER COLUMN model_requested TYPE VARCHAR(100);
EXCEPTION WHEN others THEN NULL; END $$;

DO $$ BEGIN
  ALTER TABLE request_logs ALTER COLUMN provider_used TYPE VARCHAR(100);
EXCEPTION WHEN others THEN NULL; END $$;

DO $$ BEGIN
  ALTER TABLE usage_daily ALTER COLUMN provider TYPE VARCHAR(100);
EXCEPTION WHEN others THEN NULL; END $$;

DO $$ BEGIN
  ALTER TABLE proxy_keys
    ADD COLUMN claude_account_id UUID REFERENCES claude_accounts(id) ON DELETE SET NULL;
EXCEPTION WHEN duplicate_column THEN NULL; WHEN others THEN NULL; END $$;
"""


async def init_pool() -> None:
    global _pool
    if not DATABASE_URL:
        logger.warning("DATABASE_URL not set — request logging disabled")
        return
    try:
        _pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10)
        async with _pool.acquire() as conn:
            await conn.execute(_SCHEMA)
            await seed_builtin_rules(conn)
            await seed_bootstrap_key(conn)
        logger.info("Database pool ready, schema up to date")
    except Exception as exc:
        logger.error("DB init failed (%s) — logging disabled", exc)
        _pool = None


async def close_pool() -> None:
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


def get_pool() -> Optional[asyncpg.Pool]:
    return _pool
