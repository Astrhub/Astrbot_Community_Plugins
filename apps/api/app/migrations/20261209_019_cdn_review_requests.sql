CREATE TABLE plugin_cdn_review_requests (
    plugin_id text NOT NULL REFERENCES plugin_cdn_subscriptions(plugin_id) ON DELETE CASCADE,
    generation integer NOT NULL,
    requested_version text NOT NULL,
    observed_version text NOT NULL,
    source_target jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(source_target) = 'object'),
    artifact_id text REFERENCES plugin_artifacts(id) ON DELETE SET NULL,
    state text NOT NULL CHECK (state IN ('awaiting_observation','queued','running','error','blocked','submitted')),
    lease_id text NOT NULL DEFAULT '',
    lease_until timestamptz,
    available_at timestamptz NOT NULL DEFAULT now(),
    last_error_code text NOT NULL DEFAULT '',
    observed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (plugin_id, generation, requested_version),
    CHECK (state NOT IN ('queued','running','error') OR
           (COALESCE(source_target->>'commit_sha','') ~ '^[a-f0-9]{40}$'
            AND COALESCE(source_target->>'repo_external_id','') <> ''
            AND COALESCE(source_target->>'ref','') <> ''))
);

-- Only carry a completed association forward when the immutable package confirms the version.
INSERT INTO plugin_cdn_review_requests
    (plugin_id, generation, requested_version, observed_version, state, artifact_id,
     available_at, last_error_code, observed_at)
SELECT s.plugin_id, s.generation, regexp_replace(s.requested_version, '^[vV]', ''),
       s.requested_version,
       CASE WHEN s.state = 'submitted' AND a.id IS NOT NULL THEN 'submitted'
            WHEN s.state='blocked' THEN 'blocked' ELSE 'awaiting_observation' END,
       CASE WHEN s.state = 'submitted' THEN a.id END, s.available_at, s.last_error_code, s.updated_at
FROM plugin_cdn_subscriptions s
JOIN market_plugins p ON p.id = s.plugin_id
LEFT JOIN plugin_artifacts a ON a.id = s.artifact_id AND a.plugin_id = s.plugin_id
    AND a.source_repo = COALESCE(NULLIF(p.normalized_repo, ''), lower(p.repo))
    AND a.archive_sha256 ~ '^[0-9a-f]{64}$'
    AND (a.source_type = 'upload' OR a.source_commit_sha ~ '^[0-9a-f]{40}$')
    AND a.normalized_version <> ''
    AND a.normalized_version = regexp_replace(s.requested_version, '^[vV]', '')
WHERE s.state NOT IN ('idle','disabled') AND s.requested_version <> '';

UPDATE plugin_cdn_subscriptions s SET requested_version=r.requested_version,
    state=CASE WHEN r.state='awaiting_observation' THEN 'queued' ELSE r.state END,
    artifact_id=r.artifact_id, lease_id='', lease_until=NULL
FROM plugin_cdn_review_requests r WHERE s.plugin_id = r.plugin_id;
UPDATE plugin_cdn_subscriptions SET state = 'queued'
WHERE requested_version = '' AND state NOT IN ('idle','disabled');

CREATE INDEX plugin_cdn_review_requests_due_idx ON plugin_cdn_review_requests (available_at, lease_until)
    WHERE state IN ('queued','running','error');
