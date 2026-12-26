-- Add pure ZIP hosting without reserving Git repository identities.
ALTER TABLE market_plugins
    ADD COLUMN IF NOT EXISTS hosting_mode text NOT NULL DEFAULT 'git';

ALTER TABLE market_plugins
    DROP CONSTRAINT IF EXISTS market_plugins_hosting_mode_check;
ALTER TABLE market_plugins
    ADD CONSTRAINT market_plugins_hosting_mode_check
    CHECK (hosting_mode IN ('git', 'zip'));

ALTER TABLE market_plugins
    DROP CONSTRAINT IF EXISTS market_plugins_repo_key;

DO $$
DECLARE
    index_record record;
BEGIN
    FOR index_record IN
        SELECT indexname
          FROM pg_indexes
         WHERE schemaname = current_schema()
           AND tablename = 'market_plugins'
           AND indexdef ILIKE 'CREATE UNIQUE INDEX%'
           AND lower(indexdef) LIKE '%(repo)%'
           AND indexname <> 'market_plugins_git_repo_key'
    LOOP
        EXECUTE format('DROP INDEX IF EXISTS %I', index_record.indexname);
    END LOOP;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS market_plugins_git_repo_key
    ON market_plugins (repo)
    WHERE hosting_mode = 'git' AND btrim(repo) <> '';

CREATE INDEX IF NOT EXISTS idx_market_plugins_hosting_mode
    ON market_plugins (hosting_mode);

ALTER TABLE market_submissions
    ADD COLUMN IF NOT EXISTS idempotency_key text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS request_digest text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS reservation_token text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS result_json jsonb,
    ADD COLUMN IF NOT EXISTS lease_expires_at timestamptz,
    ALTER COLUMN plugin_id DROP NOT NULL;
ALTER TABLE market_submissions DROP CONSTRAINT IF EXISTS market_submissions_plugin_required;
ALTER TABLE market_submissions ADD CONSTRAINT market_submissions_plugin_required
    CHECK (plugin_id IS NOT NULL OR (status = 'processing' AND btrim(idempotency_key) <> ''));
CREATE UNIQUE INDEX IF NOT EXISTS market_submissions_user_idempotency_key
    ON market_submissions (user_id, idempotency_key) WHERE btrim(idempotency_key) <> '';

CREATE TABLE IF NOT EXISTS zip_quarantine_cleanup (
    quarantine_key text PRIMARY KEY,
    purpose text NOT NULL DEFAULT 'quarantine' CHECK (purpose IN ('quarantine', 'published')),
    claimed_at timestamptz,
    claim_expires_at timestamptz,
    grace_until timestamptz NOT NULL DEFAULT now() + interval '15 minutes',
    queued_at timestamptz NOT NULL DEFAULT now()
);
