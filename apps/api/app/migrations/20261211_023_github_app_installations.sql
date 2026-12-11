CREATE TABLE market_github_app_installations (
    installation_id text PRIMARY KEY,
    app_id text NOT NULL DEFAULT '',
    account_id text NOT NULL,
    account_login text NOT NULL,
    account_type text NOT NULL CHECK (account_type IN ('Organization', 'User')),
    linked_user_id text NOT NULL REFERENCES market_users(id) ON DELETE RESTRICT,
    installed_by_github_id text NOT NULL DEFAULT '',
    installed_by_github_login text NOT NULL DEFAULT '',
    repository_selection text NOT NULL CHECK (repository_selection IN ('all', 'selected')),
    permissions jsonb NOT NULL DEFAULT '{}',
    status text NOT NULL CHECK (status IN ('active', 'suspended', 'deleted', 'revoked')),
    revoke_reason text NOT NULL DEFAULT '',
    synced_at timestamptz,
    revoked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX market_github_app_installations_active_user_idx
    ON market_github_app_installations (linked_user_id) WHERE status = 'active';

CREATE TABLE market_github_app_installation_repos (
    installation_id text NOT NULL REFERENCES market_github_app_installations ON DELETE CASCADE,
    repo_external_id text NOT NULL,
    normalized_repo text NOT NULL,
    repo_url text NOT NULL,
    full_name text NOT NULL,
    owner_id text NOT NULL,
    owner_login text NOT NULL,
    is_private boolean NOT NULL DEFAULT false,
    is_archived boolean NOT NULL DEFAULT false,
    disabled boolean NOT NULL DEFAULT false,
    description text NOT NULL DEFAULT '',
    fork boolean NOT NULL DEFAULT false,
    active boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (installation_id, repo_external_id)
);
CREATE UNIQUE INDEX market_github_app_installation_repos_active_repo_idx
    ON market_github_app_installation_repos (lower(normalized_repo), installation_id) WHERE active;

DO $$
DECLARE
    old_check record;
BEGIN
    FOR old_check IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'market_git_repository_bindings'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) ILIKE '%verification_method%'
    LOOP
        EXECUTE format('ALTER TABLE market_git_repository_bindings DROP CONSTRAINT %I', old_check.conname);
    END LOOP;
END $$;
ALTER TABLE market_git_repository_bindings
    ADD COLUMN installation_id text NOT NULL DEFAULT '',
    ADD CONSTRAINT market_git_repository_bindings_method_check CHECK (verification_method IN ('oauth', 'github_app')),
    ADD CONSTRAINT market_git_repository_bindings_installation_check CHECK (
        (verification_method = 'oauth' AND installation_id = '') OR
        (verification_method = 'github_app' AND installation_id <> '' AND provider = 'github')
    );
CREATE INDEX market_git_repository_bindings_installation_idx
    ON market_git_repository_bindings (installation_id) WHERE revoked_at IS NULL AND installation_id <> '';

CREATE TABLE market_github_app_webhook_deliveries (
    delivery_id text PRIMARY KEY,
    expires_at timestamptz NOT NULL
);
CREATE INDEX market_github_app_webhook_deliveries_expiry_idx
    ON market_github_app_webhook_deliveries (expires_at);
