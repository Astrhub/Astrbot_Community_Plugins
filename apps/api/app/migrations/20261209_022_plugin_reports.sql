CREATE TABLE market_plugin_reports (
    id text PRIMARY KEY,
    plugin_id text NOT NULL,
    plugin_name text NOT NULL,
    category text NOT NULL CHECK (category IN (
        'malicious_behavior', 'privacy', 'security_vulnerability', 'copyright',
        'impersonation', 'spam', 'other'
    )),
    reason text NOT NULL CHECK (char_length(reason) BETWEEN 25 AND 4000),
    -- Keep the original market IDs when a user is deleted or merged.
    reporter_id text NOT NULL,
    created_at timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'upheld', 'dismissed')),
    resolution_note text CHECK (char_length(resolution_note) BETWEEN 1 AND 2000),
    resolved_at timestamptz,
    resolved_by text,
    CHECK (
        (status = 'pending' AND resolution_note IS NULL
            AND resolved_at IS NULL AND resolved_by IS NULL)
        OR (status <> 'pending' AND resolution_note IS NOT NULL
            AND resolved_at IS NOT NULL AND resolved_by IS NOT NULL)
    )
);

CREATE INDEX market_plugin_reports_quota_idx ON market_plugin_reports (reporter_id, created_at);
CREATE INDEX market_plugin_reports_queue_idx
    ON market_plugin_reports (status, created_at DESC, id DESC);
