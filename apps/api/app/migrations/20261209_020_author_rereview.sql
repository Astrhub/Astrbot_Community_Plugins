-- A fresh review batch may reference the same immutable quarantine ZIP.
ALTER TABLE plugin_artifacts
    ADD COLUMN archive_root_id text,
    ADD COLUMN quiet_review_email boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT artifact_archive_not_self CHECK (archive_root_id <> id),
    ADD CONSTRAINT artifact_archive_identity UNIQUE (id, plugin_id, archive_sha256, quarantine_key, size_bytes),
    ADD CONSTRAINT artifact_shared_archive_fk
        FOREIGN KEY (archive_root_id, plugin_id, archive_sha256, quarantine_key, size_bytes)
        REFERENCES plugin_artifacts (id, plugin_id, archive_sha256, quarantine_key, size_bytes),
    DROP CONSTRAINT plugin_artifacts_plugin_id_archive_sha256_key,
    DROP CONSTRAINT plugin_artifacts_quarantine_key_key;

CREATE UNIQUE INDEX artifact_archive_root_sha_idx ON plugin_artifacts(plugin_id, archive_sha256)
    WHERE archive_root_id IS NULL;
CREATE UNIQUE INDEX artifact_archive_root_key_idx ON plugin_artifacts(quarantine_key)
    WHERE archive_root_id IS NULL;
CREATE INDEX artifact_review_sha_idx ON plugin_artifacts(plugin_id, archive_sha256, created_at DESC);

CREATE TABLE author_rereview_requests (
    id text PRIMARY KEY,
    actor_id text NOT NULL REFERENCES market_users(id) ON DELETE CASCADE,
    request_key uuid NOT NULL,
    plugin_id text NOT NULL,
    target_id text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    listing_version text NOT NULL,
    listing_version_updated_at timestamptz NOT NULL,
    listing_fetched_at text,
    state text NOT NULL CHECK (state IN ('fetching', 'completed', 'failed')),
    result jsonb NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (actor_id, request_key)
);
CREATE INDEX author_rereview_window_idx ON author_rereview_requests(actor_id, started_at);
CREATE UNIQUE INDEX author_rereview_fetch_idx ON author_rereview_requests(plugin_id)
    WHERE state = 'fetching';

ALTER TABLE review_decisions DROP CONSTRAINT review_decisions_action_check;
ALTER TABLE review_decisions ADD CONSTRAINT review_decisions_action_check CHECK (action IN (
    'auto_reject', 'auto_approve', 'approve', 'reject', 'request_changes', 'retry_publish',
    'revoke', 'emergency_override', 'policy_migrate', 'comment', 'manual_approve', 'retry_review',
    'author_rereview'
));
