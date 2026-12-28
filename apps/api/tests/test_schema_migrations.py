from __future__ import annotations

import asyncio
import os
from contextlib import AbstractAsyncContextManager

import asyncpg
import pytest

from app.schema_migrations import (
    SchemaMigrationError,
    SqlMigration,
    apply_schema_migrations,
    discover_schema_migrations,
)
from app.store import PgRedisMarketStore, SCHEMA_COMPATIBILITY_SQL, SCHEMA_SQL


class FakeTransaction(AbstractAsyncContextManager[None]):
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_: object) -> None:
        return None


class FakeConnection:
    def __init__(self) -> None:
        self.applied: dict[str, str] = {}
        self.executed: list[tuple[str, tuple[object, ...]]] = []

    async def __aenter__(self) -> FakeConnection:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, sql: str, *args: object) -> str:
        normalized = " ".join(sql.split())
        self.executed.append((normalized, args))
        if normalized.startswith("INSERT INTO market_schema_migrations"):
            self.applied[str(args[0])] = str(args[1])
        return "OK"

    async def fetch(self, _: str) -> list[dict[str, str]]:
        return [
            {"version": version, "checksum": checksum}
            for version, checksum in sorted(self.applied.items())
        ]

    def transaction(self) -> FakeTransaction:
        return FakeTransaction()


class LegacyNotificationConnection(FakeConnection):
    def __init__(self) -> None:
        super().__init__()
        self.has_notification_dedupe_key = False

    async def execute(self, sql: str, *args: object) -> str:
        normalized = " ".join(sql.split())
        if normalized == " ".join(SCHEMA_COMPATIBILITY_SQL.split()):
            self.has_notification_dedupe_key = True
        if "market_notifications_dedupe_idx" in normalized:
            assert self.has_notification_dedupe_key
        return await super().execute(sql, *args)

    async def fetchval(self, *_: object) -> str:
        return "done"


class FakePool:
    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection

    def acquire(self) -> FakeConnection:
        return self.connection


def migration(version: str, sql: str) -> SqlMigration:
    return SqlMigration(version=version, checksum=f"sha-{version}", sql=sql)


def test_schema_migrations_apply_in_version_order_and_are_idempotent() -> None:
    connection = FakeConnection()
    migrations = [
        migration("20260710_002_second", "SELECT 'second'"),
        migration("20260710_001_first", "SELECT 'first'"),
    ]

    first = asyncio.run(apply_schema_migrations(connection, migrations))
    second = asyncio.run(apply_schema_migrations(connection, migrations))

    assert first == ["20260710_001_first", "20260710_002_second"]
    assert second == []
    assert connection.applied == {
        "20260710_001_first": "sha-20260710_001_first",
        "20260710_002_second": "sha-20260710_002_second",
    }
    migration_sql = [sql for sql, _ in connection.executed if sql.startswith("SELECT '")]
    assert migration_sql == ["SELECT 'first'", "SELECT 'second'"]


def test_store_bootstrap_adds_legacy_notification_column_before_schema_indexes() -> None:
    connection = LegacyNotificationConnection()
    store = PgRedisMarketStore("postgresql://unused", "redis://unused", 60)
    store.pool = FakePool(connection)  # type: ignore[assignment]

    asyncio.run(store._ensure_schema())

    assert connection.has_notification_dedupe_key is True
    assert connection.executed[0][0] == " ".join(SCHEMA_COMPATIBILITY_SQL.split())
    assert connection.executed[1][0] == " ".join(SCHEMA_SQL.split())


def test_schema_migrations_reject_changed_checksum() -> None:
    connection = FakeConnection()
    connection.applied["20260710_001_first"] = "old-checksum"

    with pytest.raises(SchemaMigrationError, match="checksum mismatch"):
        asyncio.run(
            apply_schema_migrations(
                connection,
                [migration("20260710_001_first", "SELECT 'changed'")],
            )
        )

    assert any(sql.startswith("SELECT pg_advisory_unlock") for sql, _ in connection.executed)


def test_schema_migrations_reject_duplicate_versions() -> None:
    with pytest.raises(SchemaMigrationError, match="Duplicate schema migration versions"):
        asyncio.run(
            apply_schema_migrations(
                FakeConnection(),
                [
                    migration("20260710_001_same", "SELECT 1"),
                    migration("20260710_001_same", "SELECT 2"),
                ],
            )
        )


def test_artifact_foundation_migration_declares_required_schema() -> None:
    migrations = discover_schema_migrations()

    assert [item.version for item in migrations] == [
        "20260710_001_artifact_foundation",
        "20260710_002_artifact_advanced_review",
        "20260715_003_review_policy_snapshot",
        "20260717_004_review_observability",
        "20260910_005_plugin_namespace",
        "20260927_006_manual_review",
        "20260927_007_optional_cdn",
        "20261001_008_plugin_version_updated_at",
        "20261008_009_plugin_listed_at",
        "20261122_010_plugin_author_name_identity",
        "20261124_011_email_accounts_and_oauth_identities",
        "20261124_012_git_providers_and_oauth_credentials",
        "20261125_013_object_storage",
        "20261126_014_announcement_management",
        "20261126_015_download_tracking",
        "20261127_016_user_uploaded_avatar",
        "20261127_017_user_sessions",
        "20261128_018_official_plugin_categories",
        "20261209_019_cdn_review_requests",
        "20261209_020_author_rereview",
        "20261209_021_comment_image_storage_purpose",
        "20261209_022_plugin_reports",
        "20261211_023_github_app_installations",
        "20261211_024_plugin_management_grants",
        "20261213_025_plugin_ranking_views",
        "20261213_026_user_profile_bio",
        "20261219_027_external_review_requests",
        "20261219_028_author_rereview_modes",
        "20261225_029_pyright_and_review_extensions",
        "20261226_030_worker_idle_perf_and_storage_revision",
        "20261226_031_zip_plugin_hosting",
        "20261227_032_decision_model_category_backfill",
    ]
    sql = migrations[0].sql
    for table in (
        "plugin_artifacts",
        "artifact_files",
        "review_runs",
        "review_findings",
        "review_decisions",
        "artifact_jobs",
        "outbox_events",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    for column in ("repo_version", "current_artifact_id", "category", "category_source"):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in sql
    assert "plugin_artifacts_published_version_idx" in sql
    assert "market_plugins_current_artifact_fk" in sql


def test_zip_plugin_hosting_migration_declares_conditional_git_identity() -> None:
    migration = next(
        item
        for item in discover_schema_migrations()
        if item.version == "20261226_031_zip_plugin_hosting"
    )
    assert migration.version == "20261226_031_zip_plugin_hosting"
    sql = migration.sql
    assert "ADD COLUMN IF NOT EXISTS hosting_mode" in sql
    assert "DROP CONSTRAINT IF EXISTS market_plugins_repo_key" in sql
    for schema in (SCHEMA_SQL, sql):
        assert "CHECK (hosting_mode IN ('git', 'zip'))" in schema
        assert "market_plugins_git_repo_key" in schema
        assert "hosting_mode = 'git' AND btrim(repo) <> ''" in schema
        assert "idx_market_plugins_hosting_mode" in schema
        assert "market_submissions_user_idempotency_key" in schema
        assert "(user_id, idempotency_key) WHERE btrim(idempotency_key) <> ''" in schema
    assert "idx_market_plugins_hosting_mode" in sql


def test_artifact_advanced_review_migration_declares_required_schema() -> None:
    migrations = discover_schema_migrations()

    sql = migrations[1].sql
    for table in (
        "artifact_file_diffs",
        "artifact_dependency_edges",
        "runtime_dispatches",
        "review_finding_events",
        "review_comments",
        "review_comment_events",
        "review_policies",
        "review_policy_events",
        "artifact_sboms",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    for column in ("suggested_category", "category_confidence", "category_reason"):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in sql
    for column in (
        "policy_version_id",
        "supersedes_artifact_id",
        "review_coverage",
        "automated_review_completed_at",
    ):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in sql
    for index in (
        "review_policies_active_default_idx",
        "artifact_file_diffs_identity_idx",
        "artifact_dependency_edges_identity_idx",
        "runtime_dispatches_active_run_idx",
        "review_runs_idempotency_idx",
    ):
        assert index in sql
    assert "'changes_requested'" in sql
    assert "'auto_approve'" in sql
    assert "'request_changes'" in sql
    assert "'runtime_dispatch'" in sql
    assert "enforce_plugin_artifact_lineage_same_plugin" in sql
    assert "enforce_runtime_dispatch_run_artifact" in sql


def test_review_observability_migration_declares_bounded_heartbeat_schema() -> None:
    migrations = discover_schema_migrations()

    sql = migrations[3].sql
    assert "CREATE TABLE IF NOT EXISTS review_worker_heartbeats" in sql
    assert "worker_kind IN ('artifact_worker', 'runtime_runner')" in sql
    assert "jsonb_typeof(components) = 'object'" in sql
    assert "active_count <= capacity" in sql
    assert "review_worker_heartbeats_fresh_idx" in sql


def test_review_policy_snapshot_migration_adds_explicit_migration_audit_action() -> None:
    sql = discover_schema_migrations()[2].sql

    assert "'policy_migrate'" in sql
    assert "review_decisions_policy_migrate_reason_check" in sql
    assert "review_decisions_policy_migration_idx" in sql


def test_git_providers_migration_declares_credentials_bindings_and_git_source_type() -> None:
    sql = discover_schema_migrations()[11].sql

    assert "CREATE TABLE IF NOT EXISTS market_oauth_credentials" in sql
    assert "CREATE TABLE IF NOT EXISTS market_git_repository_bindings" in sql
    assert "market_git_repository_bindings_active_repo_idx" in sql
    assert "market_plugins_normalized_repo_key" in sql
    assert "ADD COLUMN IF NOT EXISTS repo_provider" in sql
    assert "ADD COLUMN IF NOT EXISTS repo_external_id" in sql
    assert "ADD COLUMN IF NOT EXISTS normalized_repo" in sql
    assert "CHECK (source_type IN ('upload', 'github', 'git'))" in sql


def test_object_storage_migration_declares_profiles_migrations_aliases_and_blobs() -> None:
    sql = discover_schema_migrations()[12].sql

    for table in (
        "market_storage_secrets",
        "market_storage_profiles",
        "market_storage_bindings",
        "market_storage_objects",
        "market_storage_url_aliases",
        "market_storage_migrations",
        "market_storage_migration_items",
        "market_storage_blob_objects",
        "market_storage_blob_chunks",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    assert "CHECK (purpose IN ('artifact-published', 'avatar'))" in sql
    assert "market_storage_objects_active_locator_idx" in sql
    assert "REFERENCES market_storage_blob_objects(id) ON DELETE CASCADE" in sql


def test_comment_image_storage_purpose_migration_updates_all_purpose_checks() -> None:
    sql = discover_schema_migrations()[20].sql

    for table in (
        "market_storage_bindings",
        "market_storage_objects",
        "market_storage_url_aliases",
        "market_storage_migrations",
    ):
        assert f"ALTER TABLE {table}" in sql
    assert "'comment-image'" in sql


def test_artifact_migrations_against_postgres() -> None:
    database_url = os.getenv("ASTRBOT_TEST_DATABASE_URL", "")
    if not database_url:
        pytest.skip("Set ASTRBOT_TEST_DATABASE_URL to run migration integration test")

    asyncio.run(run_artifact_migrations(database_url))


async def run_artifact_migrations(database_url: str) -> None:
    connection = await asyncpg.connect(database_url)
    transaction = connection.transaction()
    await transaction.start()
    try:
        await connection.execute("SET LOCAL search_path TO pg_temp")
        await connection.execute(SCHEMA_SQL)

        first = await apply_schema_migrations(connection)
        second = await apply_schema_migrations(connection)

        assert first == [
            "20260710_001_artifact_foundation",
            "20260710_002_artifact_advanced_review",
            "20260715_003_review_policy_snapshot",
            "20260717_004_review_observability",
            "20260910_005_plugin_namespace",
            "20260927_006_manual_review",
            "20260927_007_optional_cdn",
            "20261001_008_plugin_version_updated_at",
            "20261008_009_plugin_listed_at",
            "20261122_010_plugin_author_name_identity",
            "20261124_011_email_accounts_and_oauth_identities",
            "20261124_012_git_providers_and_oauth_credentials",
            "20261125_013_object_storage",
            "20261126_014_announcement_management",
            "20261126_015_download_tracking",
            "20261127_016_user_uploaded_avatar",
            "20261127_017_user_sessions",
            "20261128_018_official_plugin_categories",
            "20261209_019_cdn_review_requests",
            "20261209_020_author_rereview",
            "20261209_021_comment_image_storage_purpose",
            "20261209_022_plugin_reports",
            "20261211_023_github_app_installations",
            "20261211_024_plugin_management_grants",
            "20261213_025_plugin_ranking_views",
            "20261213_026_user_profile_bio",
            "20261219_027_external_review_requests",
            "20261219_028_author_rereview_modes",
            "20261225_029_pyright_and_review_extensions",
            "20261226_030_worker_idle_perf_and_storage_revision",
            "20261226_031_zip_plugin_hosting",
            "20261227_032_decision_model_category_backfill",
        ]
        assert second == []
        table_names = await connection.fetch(
            """
            SELECT table_name
              FROM information_schema.tables
             WHERE table_schema = current_schema()
            """
        )
        tables = {str(row["table_name"]) for row in table_names}
        assert {
            "market_plugins",
            "market_plugin_reports",
            "market_github_app_installations",
            "market_github_app_installation_repos",
            "market_github_app_webhook_deliveries",
            "plugin_management_grants",
            "plugin_management_grant_plugins",
            "plugin_artifacts",
            "artifact_files",
            "review_runs",
            "review_findings",
            "review_decisions",
            "artifact_jobs",
            "outbox_events",
            "artifact_file_diffs",
            "artifact_dependency_edges",
            "runtime_dispatches",
            "review_finding_events",
            "review_comments",
            "review_comment_events",
            "review_policies",
            "review_policy_events",
            "artifact_sboms",
            "market_schema_migrations",
            "market_plugin_download_windows",
            "market_plugin_daily_views",
            "market_plugin_view_visitors",
            "external_review_requests",
            "external_review_reports",
        } <= tables
        plugin_columns = await connection.fetch(
            """
            SELECT column_name
              FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name = 'market_plugins'
            """
        )
        columns = {str(row["column_name"]) for row in plugin_columns}
        assert {
            "repo_version",
            "current_artifact_id",
            "category",
            "category_source",
            "suggested_category",
            "category_confidence",
            "category_reason",
            "download_count",
        } <= columns

        user_columns = await connection.fetch(
            """
            SELECT column_name
              FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name = 'market_users'
            """
        )
        assert "bio" in {str(row["column_name"]) for row in user_columns}

        artifact_columns = await connection.fetch(
            """
            SELECT column_name
              FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name = 'plugin_artifacts'
            """
        )
        assert {
            "policy_version_id",
            "supersedes_artifact_id",
            "review_coverage",
            "automated_review_completed_at",
        } <= {str(row["column_name"]) for row in artifact_columns}

        rereview_columns = await connection.fetch(
            """
            SELECT column_name
              FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name = 'author_rereview_requests'
            """
        )
        assert {"mode", "request_sha256"} <= {str(row["column_name"]) for row in rereview_columns}

        run_columns = await connection.fetch(
            """
            SELECT column_name
              FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name = 'review_runs'
            """
        )
        assert {
            "tool_name",
            "tool_version",
            "policy_version_id",
            "input_sha256",
            "output_sha256",
            "coverage",
            "queued_at",
        } <= {str(row["column_name"]) for row in run_columns}

        index_rows = await connection.fetch(
            """
            SELECT indexname
              FROM pg_indexes
             WHERE schemaname = current_schema()
            """
        )
        indexes = {str(row["indexname"]) for row in index_rows}
        assert {
            "review_policies_active_default_idx",
            "artifact_file_diffs_identity_idx",
            "runtime_dispatches_active_run_idx",
            "uq_plugin_management_grants_live",
            "idx_plugin_management_grants_owner",
            "idx_plugin_management_grants_grantee",
            "idx_plugin_management_grant_plugins_plugin",
        } <= indexes
        constraint_row = await connection.fetchrow(
            """
            SELECT pg_get_constraintdef(oid) AS definition
              FROM pg_constraint
             WHERE conname = 'review_runs_type_check'
               AND conrelid = 'review_runs'::regclass
            """
        )
        assert constraint_row is not None
        assert "'pyright_typecheck'" in str(constraint_row["definition"])
    finally:
        await transaction.rollback()
        await connection.close()


def test_plugin_management_grants_migration_and_inline_schema_declare_grants() -> None:
    migration_sql = next(
        item.sql
        for item in discover_schema_migrations()
        if item.version == "20261211_024_plugin_management_grants"
    )

    for sql in (migration_sql, SCHEMA_SQL):
        for table in ("plugin_management_grants", "plugin_management_grant_plugins"):
            assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
        for index in (
            "uq_plugin_management_grants_live",
            "idx_plugin_management_grants_owner",
            "idx_plugin_management_grants_grantee",
            "idx_plugin_management_grant_plugins_plugin",
        ):
            assert index in sql
    for column in (
        "owner_user_id",
        "grantee_user_id",
        "scope",
        "status",
        "note",
        "invited_at",
        "expires_at",
        "accepted_at",
        "ended_at",
        "updated_at",
    ):
        assert column in migration_sql
    assert "REFERENCES market_users(id) ON DELETE CASCADE" in migration_sql
    assert "REFERENCES market_plugins(id) ON DELETE CASCADE" in migration_sql
    assert "CHECK (owner_user_id <> grantee_user_id)" in migration_sql
    assert "WHERE status IN ('pending', 'active')" in migration_sql


def test_plugin_ranking_views_migration_declares_views_and_trend_indexes() -> None:
    migration_sql = next(
        item.sql
        for item in discover_schema_migrations()
        if item.version == "20261213_025_plugin_ranking_views"
    )

    for table in ("market_plugin_daily_views", "market_plugin_view_visitors"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in migration_sql
    for index in (
        "market_plugin_daily_views_date_idx",
        "market_plugin_view_visitors_date_idx",
        "market_plugin_likes_recent_idx",
        "market_comments_recent_idx",
    ):
        assert index in migration_sql
    assert "REFERENCES market_plugins(id) ON DELETE CASCADE" in migration_sql


def test_user_profile_bio_migration_and_inline_schema_declare_bio_column() -> None:
    migration_sql = next(
        item.sql
        for item in discover_schema_migrations()
        if item.version == "20261213_026_user_profile_bio"
    )

    assert "ALTER TABLE market_users" in migration_sql
    assert "ADD COLUMN IF NOT EXISTS bio text NOT NULL DEFAULT ''" in migration_sql
    assert "CHECK (char_length(bio) <= 500)" in migration_sql
    assert "bio text NOT NULL DEFAULT '' CHECK (char_length(bio) <= 500)" in SCHEMA_SQL


def test_external_review_requests_migration_declares_tables_constraints_and_check_lists() -> None:
    migration_sql = next(
        item.sql
        for item in discover_schema_migrations()
        if item.version == "20261219_027_external_review_requests"
    )

    for table in ("external_review_requests", "external_review_reports"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in migration_sql
    for index in (
        "external_review_requests_active_artifact_idx",
        "external_review_requests_artifact_idx",
        "external_review_requests_reconcile_idx",
        "external_review_reports_artifact_idx",
        "review_worker_heartbeats_external_idx",
    ):
        assert index in migration_sql
    for column in (
        "request_id",
        "artifact_id",
        "attempt",
        "reviewer_id",
        "policy_version_id",
        "source_snapshot",
        "target_snapshot",
        "request_body",
        "request_sha256",
        "external_job_id",
        "phase",
        "request_state",
        "last_sequence",
        "queued_at",
        "started_at",
        "last_heartbeat_at",
        "last_reconciled_at",
        "next_reconcile_at",
        "queue_deadline_at",
        "execution_deadline_at",
        "deadline_at",
        "finished_at",
        "terminal_status",
        "superseded_at",
        "superseded_by_request_id",
        "superseded_reason",
    ):
        assert column in migration_sql
    assert "UNIQUE (artifact_id, attempt)" in migration_sql
    assert "PRIMARY KEY (request_id, sequence)" in migration_sql
    assert "octet_length(request_body) <= 65536" in migration_sql
    assert "octet_length(body) <= 1048576" in migration_sql
    assert "external_review_dispatch" in migration_sql
    assert "external_review_reconcile" in migration_sql
    assert "archive_verify" in migration_sql
    assert "egress_observation" in migration_sql
    assert "triage_small_llm" in migration_sql
    assert "ocr_deep_review" in migration_sql
    assert "worker_kind IN ('artifact_worker', 'external_reviewer', 'runtime_runner')" in (
        migration_sql
    )
    assert "queue_length" in migration_sql
    assert "sampled_at" in migration_sql
    assert "heartbeat_id" in migration_sql
    assert "instance_id" in migration_sql
    assert "tool_versions" in migration_sql
    assert "ruleset_updated_at" in migration_sql
    assert "review_findings_source_check" not in migration_sql


def test_author_rereview_modes_migration_declares_mode_and_hash_checks() -> None:
    migrations = discover_schema_migrations()
    sql = next(
        item.sql for item in migrations if item.version == "20261219_028_author_rereview_modes"
    )
    assert "ADD COLUMN IF NOT EXISTS mode text NOT NULL DEFAULT 'git_refresh'" in sql
    assert "author_rereview_requests_mode_check" in sql
    assert "CHECK (mode IN ('git_refresh', 'reuse_existing', 'upload_new'))" in sql
    assert "ADD COLUMN IF NOT EXISTS request_sha256 text NOT NULL DEFAULT ''" in sql
    assert "author_rereview_requests_request_sha256_check" in sql
    assert "CHECK (request_sha256 = '' OR request_sha256 ~ '^[a-f0-9]{64}$')" in sql


def test_pyright_review_extensions_migration_029_widens_only_run_types() -> None:
    migrations = discover_schema_migrations()
    migration_029 = next(
        item for item in migrations if item.version == "20261225_029_pyright_and_review_extensions"
    )
    assert migration_029.version == "20261225_029_pyright_and_review_extensions"
    sql = migration_029.sql
    assert "DROP CONSTRAINT IF EXISTS review_runs_type_check" in sql
    assert "ADD CONSTRAINT review_runs_type_check" in sql
    assert "'pyright_typecheck'" in sql
    for run_type in (
        "precheck",
        "static",
        "diff",
        "import_graph",
        "runtime",
        "category",
        "clamav",
        "yara",
        "dependency",
        "llm_package",
        "llm_file",
        "llm_summary",
        "routing",
        "archive_verify",
        "egress_observation",
        "triage_small_llm",
        "ocr_deep_review",
    ):
        assert f"'{run_type}'" in sql
    assert "ADD COLUMN" not in sql
    assert "DROP TABLE" not in sql
    assert "artifact_jobs" not in sql


def test_worker_idle_perf_migration_030_declares_revision_trigger_and_indexes() -> None:
    migrations = discover_schema_migrations()
    migration = next(
        item
        for item in migrations
        if item.version == "20261226_030_worker_idle_perf_and_storage_revision"
    )

    assert migration.version == "20261226_030_worker_idle_perf_and_storage_revision"
    sql = migration.sql
    assert "CREATE TABLE IF NOT EXISTS market_storage_objects_meta" in sql
    assert "CREATE OR REPLACE FUNCTION market_storage_objects_bump_revision()" in sql
    assert "TG_TABLE_SCHEMA" in sql
    assert "current_schema()" in sql
    assert "CREATE TRIGGER market_storage_objects_revision_trg" in sql
    assert "BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON %I.market_storage_objects" in sql
    for index in (
        "artifact_jobs_running_lease_idx",
        "outbox_events_running_lease_idx",
        "review_worker_heartbeats_expires_idx",
        "external_review_reports_retention_idx",
    ):
        assert f"CREATE INDEX IF NOT EXISTS {index}" in sql
