-- Support Git refresh, reuse-existing ZIP, and upload-new ZIP modes in author_rereview_requests.

ALTER TABLE author_rereview_requests
    ADD COLUMN IF NOT EXISTS mode text NOT NULL DEFAULT 'git_refresh';
ALTER TABLE author_rereview_requests
    DROP CONSTRAINT IF EXISTS author_rereview_requests_mode_check;
ALTER TABLE author_rereview_requests
    ADD CONSTRAINT author_rereview_requests_mode_check
    CHECK (mode IN ('git_refresh', 'reuse_existing', 'upload_new'));

ALTER TABLE author_rereview_requests
    ADD COLUMN IF NOT EXISTS request_sha256 text NOT NULL DEFAULT '';
ALTER TABLE author_rereview_requests
    DROP CONSTRAINT IF EXISTS author_rereview_requests_request_sha256_check;
ALTER TABLE author_rereview_requests
    ADD CONSTRAINT author_rereview_requests_request_sha256_check
    CHECK (request_sha256 = '' OR request_sha256 ~ '^[a-f0-9]{64}$');
