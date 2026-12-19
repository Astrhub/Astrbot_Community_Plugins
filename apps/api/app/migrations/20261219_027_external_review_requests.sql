-- Incremental schema for the external review control plane. Only new tables, indexes,
-- widened value lists and defaulted columns are added; existing tables and rows keep
-- their previous columns, constraints and data.

ALTER TABLE artifact_jobs
    DROP CONSTRAINT IF EXISTS artifact_jobs_type_check;
ALTER TABLE artifact_jobs
    ADD CONSTRAINT artifact_jobs_type_check
    CHECK (
        type IN (
            'precheck', 'static_scan', 'publish', 'revoke', 'outbox',
            'cleanup_orphan', 'diff_graph', 'clamav_scan', 'yara_scan',
            'runtime_dispatch', 'runtime_collect', 'dependency_scan',
            'category', 'llm_package', 'llm_file', 'llm_summary',
            'route_review', 'external_review_dispatch', 'external_review_reconcile'
        )
    );

ALTER TABLE review_runs
    DROP CONSTRAINT IF EXISTS review_runs_type_check;
ALTER TABLE review_runs
    ADD CONSTRAINT review_runs_type_check
    CHECK (
        type IN (
            'precheck', 'static', 'diff', 'import_graph', 'runtime',
            'category', 'clamav', 'yara', 'dependency',
            'llm_package', 'llm_file', 'llm_summary', 'routing',
            'archive_verify', 'egress_observation', 'triage_small_llm',
            'ocr_deep_review'
        )
    );

-- review_findings.source keeps its nine existing values. The external checks map onto them:
-- archive_verify -> precheck, static_ast_graph -> static, yara_offline -> yara,
-- runtime/egress_observation -> runtime, osv_dependency -> dependency,
-- triage_small_llm/ocr_deep_review -> llm. No new source value is added.

ALTER TABLE review_worker_heartbeats
    DROP CONSTRAINT IF EXISTS review_worker_heartbeats_worker_kind_check;
ALTER TABLE review_worker_heartbeats
    ADD CONSTRAINT review_worker_heartbeats_worker_kind_check
    CHECK (worker_kind IN ('artifact_worker', 'external_reviewer', 'runtime_runner'));
ALTER TABLE review_worker_heartbeats
    ADD COLUMN IF NOT EXISTS queue_length integer NOT NULL DEFAULT 0;
ALTER TABLE review_worker_heartbeats
    DROP CONSTRAINT IF EXISTS review_worker_heartbeats_queue_length_check;
ALTER TABLE review_worker_heartbeats
    ADD CONSTRAINT review_worker_heartbeats_queue_length_check
    CHECK (queue_length >= 0 AND queue_length <= 100000);
ALTER TABLE review_worker_heartbeats
    ADD COLUMN IF NOT EXISTS sampled_at timestamptz;
ALTER TABLE review_worker_heartbeats
    ADD COLUMN IF NOT EXISTS heartbeat_id text NOT NULL DEFAULT '';
ALTER TABLE review_worker_heartbeats
    ADD COLUMN IF NOT EXISTS instance_id text NOT NULL DEFAULT '';
ALTER TABLE review_worker_heartbeats
    ADD COLUMN IF NOT EXISTS tool_versions jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE review_worker_heartbeats
    DROP CONSTRAINT IF EXISTS review_worker_heartbeats_tool_versions_object_check;
ALTER TABLE review_worker_heartbeats
    ADD CONSTRAINT review_worker_heartbeats_tool_versions_object_check
    CHECK (jsonb_typeof(tool_versions) = 'object');
ALTER TABLE review_worker_heartbeats
    ADD COLUMN IF NOT EXISTS ruleset_updated_at timestamptz;

CREATE INDEX IF NOT EXISTS review_worker_heartbeats_external_idx
    ON review_worker_heartbeats(worker_kind, expires_at DESC, observed_at DESC)
    WHERE worker_kind = 'external_reviewer';

CREATE TABLE IF NOT EXISTS external_review_requests (
    request_id text PRIMARY KEY CHECK (
        request_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
    ),
    artifact_id text NOT NULL REFERENCES plugin_artifacts(id) ON DELETE CASCADE,
    attempt integer NOT NULL CHECK (attempt >= 1 AND attempt <= 100),
    reviewer_id text NOT NULL CHECK (
        reviewer_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
    ),
    policy_version_id text NOT NULL REFERENCES review_policies(id) ON DELETE RESTRICT,
    source_snapshot jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (
        jsonb_typeof(source_snapshot) = 'object'
    ),
    target_snapshot jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (
        jsonb_typeof(target_snapshot) = 'object'
    ),
    request_body bytea NOT NULL CHECK (octet_length(request_body) <= 65536),
    request_sha256 text NOT NULL CHECK (request_sha256 ~ '^[a-f0-9]{64}$'),
    external_job_id text NOT NULL DEFAULT '',
    phase text NOT NULL DEFAULT 'pending_dispatch' CHECK (
        phase IN (
            'pending_dispatch', 'queued', 'running', 'completed', 'degraded', 'failed',
            'queue_timeout', 'execution_timeout', 'external_review_timeout',
            'cancelled'
        )
    ),
    request_state text NOT NULL DEFAULT 'active' CHECK (
        request_state IN ('active', 'terminal', 'superseded', 'cancelled')
    ),
    last_sequence integer NOT NULL DEFAULT 0 CHECK (last_sequence >= 0),
    queued_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    last_heartbeat_at timestamptz,
    last_reconciled_at timestamptz,
    next_reconcile_at timestamptz,
    reconcile_backoff_seconds integer NOT NULL DEFAULT 0 CHECK (
        reconcile_backoff_seconds >= 0 AND reconcile_backoff_seconds <= 3600
    ),
    queue_deadline_at timestamptz NOT NULL,
    execution_deadline_at timestamptz,
    deadline_at timestamptz NOT NULL,
    finished_at timestamptz,
    terminal_status text NOT NULL DEFAULT '' CHECK (
        terminal_status IN (
            '', 'completed', 'degraded', 'failed', 'queue_timeout',
            'execution_timeout', 'external_review_timeout', 'manual_decided',
            'cancelled'
        )
    ),
    terminal_reason text NOT NULL DEFAULT '',
    superseded_at timestamptz,
    superseded_by_request_id text REFERENCES external_review_requests(request_id)
        ON DELETE SET NULL,
    superseded_reason text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (artifact_id, attempt),
    CHECK (deadline_at >= queue_deadline_at),
    CHECK (queue_deadline_at >= queued_at),
    CHECK (started_at IS NULL OR started_at >= queued_at),
    CHECK (finished_at IS NULL OR request_state <> 'active'),
    CHECK (request_state <> 'superseded' OR superseded_reason <> '')
);

-- At most one active request per artifact; superseded and terminal rows remain readable.
CREATE UNIQUE INDEX IF NOT EXISTS external_review_requests_active_artifact_idx
    ON external_review_requests(artifact_id)
    WHERE request_state = 'active';
CREATE INDEX IF NOT EXISTS external_review_requests_artifact_idx
    ON external_review_requests(artifact_id, attempt DESC);
CREATE INDEX IF NOT EXISTS external_review_requests_reconcile_idx
    ON external_review_requests(phase, next_reconcile_at)
    WHERE request_state = 'active';

CREATE TABLE IF NOT EXISTS external_review_reports (
    request_id text NOT NULL REFERENCES external_review_requests(request_id) ON DELETE CASCADE,
    sequence integer NOT NULL CHECK (sequence >= 1 AND sequence <= 2147483647),
    artifact_id text NOT NULL REFERENCES plugin_artifacts(id) ON DELETE CASCADE,
    status text NOT NULL CHECK (
        status IN ('queued', 'in_progress', 'completed', 'degraded', 'failed')
    ),
    body bytea NOT NULL CHECK (octet_length(body) <= 1048576),
    body_sha256 text NOT NULL CHECK (body_sha256 ~ '^[a-f0-9]{64}$'),
    received_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (request_id, sequence)
);

CREATE INDEX IF NOT EXISTS external_review_reports_artifact_idx
    ON external_review_reports(artifact_id, received_at DESC);
