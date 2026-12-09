-- Allow dedicated 'comment-image' object storage purpose alongside default avatar fallback.

ALTER TABLE market_storage_bindings
    DROP CONSTRAINT IF EXISTS market_storage_bindings_purpose_check;
ALTER TABLE market_storage_bindings
    ADD CONSTRAINT market_storage_bindings_purpose_check
    CHECK (purpose IN ('artifact-quarantine', 'artifact-published', 'avatar', 'comment-image'));

ALTER TABLE market_storage_objects
    DROP CONSTRAINT IF EXISTS market_storage_objects_purpose_check;
ALTER TABLE market_storage_objects
    ADD CONSTRAINT market_storage_objects_purpose_check
    CHECK (purpose IN ('artifact-quarantine', 'artifact-published', 'avatar', 'comment-image'));

ALTER TABLE market_storage_url_aliases
    DROP CONSTRAINT IF EXISTS market_storage_url_aliases_purpose_check;
ALTER TABLE market_storage_url_aliases
    ADD CONSTRAINT market_storage_url_aliases_purpose_check
    CHECK (purpose IN ('artifact-published', 'avatar', 'comment-image'));

ALTER TABLE market_storage_migrations
    DROP CONSTRAINT IF EXISTS market_storage_migrations_purpose_check;
ALTER TABLE market_storage_migrations
    ADD CONSTRAINT market_storage_migrations_purpose_check
    CHECK (purpose IN ('artifact-quarantine', 'artifact-published', 'avatar', 'comment-image'));
