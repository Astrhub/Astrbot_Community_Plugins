CREATE TABLE IF NOT EXISTS plugin_management_grants (
    id text PRIMARY KEY,
    owner_user_id text NOT NULL REFERENCES market_users(id) ON DELETE CASCADE,
    grantee_user_id text NOT NULL REFERENCES market_users(id) ON DELETE CASCADE,
    scope text NOT NULL CHECK (scope IN ('selected', 'all_future')),
    status text NOT NULL CHECK (status IN ('pending', 'active', 'declined', 'revoked', 'left', 'expired')),
    note text NOT NULL DEFAULT '',
    invited_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    accepted_at timestamptz,
    ended_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (owner_user_id <> grantee_user_id)
);

CREATE TABLE IF NOT EXISTS plugin_management_grant_plugins (
    grant_id text NOT NULL REFERENCES plugin_management_grants(id) ON DELETE CASCADE,
    plugin_id text NOT NULL REFERENCES market_plugins(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (grant_id, plugin_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_plugin_management_grants_live
    ON plugin_management_grants (owner_user_id, grantee_user_id)
    WHERE status IN ('pending', 'active');
CREATE INDEX IF NOT EXISTS idx_plugin_management_grants_owner
    ON plugin_management_grants (owner_user_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_plugin_management_grants_grantee
    ON plugin_management_grants (grantee_user_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_plugin_management_grant_plugins_plugin
    ON plugin_management_grant_plugins (plugin_id);
