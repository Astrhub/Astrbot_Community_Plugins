CREATE TABLE IF NOT EXISTS market_storage_objects_meta (
    singleton boolean PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    revision bigint NOT NULL DEFAULT 1 CHECK (revision >= 1),
    updated_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO market_storage_objects_meta (singleton, revision)
VALUES (TRUE, 1)
ON CONFLICT (singleton) DO NOTHING;

CREATE OR REPLACE FUNCTION market_storage_objects_bump_revision()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    EXECUTE format(
        'INSERT INTO %I.market_storage_objects_meta (singleton, revision, updated_at) '
        'VALUES (TRUE, 1, now()) '
        'ON CONFLICT (singleton) DO UPDATE '
        'SET revision = %I.market_storage_objects_meta.revision + 1, updated_at = now()',
        TG_TABLE_SCHEMA,
        TG_TABLE_SCHEMA
    );
    RETURN NULL;
END;
$$;

DO $$
DECLARE
    target_schema text := current_schema();
BEGIN
    EXECUTE format(
        'DROP TRIGGER IF EXISTS market_storage_objects_revision_trg ON %I.market_storage_objects',
        target_schema
    );
    EXECUTE format(
        'CREATE TRIGGER market_storage_objects_revision_trg '
        'BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON %I.market_storage_objects '
        'FOR EACH STATEMENT '
        'EXECUTE FUNCTION %I.market_storage_objects_bump_revision()',
        target_schema,
        target_schema
    );
END;
$$;

CREATE INDEX IF NOT EXISTS artifact_jobs_running_lease_idx
    ON artifact_jobs (lease_expires_at, created_at)
    WHERE status = 'running';

CREATE INDEX IF NOT EXISTS outbox_events_running_lease_idx
    ON outbox_events (lease_expires_at, created_at)
    WHERE status = 'running';

CREATE INDEX IF NOT EXISTS review_worker_heartbeats_expires_idx
    ON review_worker_heartbeats (expires_at);

CREATE INDEX IF NOT EXISTS external_review_reports_retention_idx
    ON external_review_reports (status, received_at, request_id)
    WHERE status IN ('queued', 'in_progress');
