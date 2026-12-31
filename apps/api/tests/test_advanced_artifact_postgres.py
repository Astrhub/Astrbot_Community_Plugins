from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Any, Optional
from unittest.mock import patch

import asyncpg
from asyncpg.pool import PoolAcquireContext, PoolConnectionProxy
from asyncpg.transaction import Transaction
import pytest

from app.artifacts.archive import PrecheckError
from app.artifacts.content import ArtifactContentService
from app.artifacts.diff import ArtifactDiffService, DiffBuildError, manifest_tree_sha256
from app.artifacts.history import ReviewHistoryService
from app.artifacts.models import ArtifactErrorCode, PublicationStatus, ReviewStatus
from app.artifacts.policy_service import ReviewPolicyService, ReviewPolicyServiceError
from app.artifacts.repository import ConnectionLike, PgArtifactRepository
from app.artifacts.review_source import ReviewSource
from app.artifacts.storage import LocalArtifactStorage, build_content_key
from app.config import load_settings
from app.cdn import CdnSubscriptions
from app.store import PgRedisMarketStore
from app.object_storage.manager import StorageManager
from app.object_storage.models import (
    StorageBackend,
    StorageObjectRecord,
    StorageObjectStatus,
    StorageProfile,
    StorageProfileStatus,
    StoragePurpose,
)
from app.object_storage.repository import PgObjectStorageRepository
from tests.support.services import database_url, isolated_database

pytestmark = pytest.mark.integration


class ConnectionLease(AbstractAsyncContextManager[asyncpg.Connection]):
    def __init__(self, connection: asyncpg.Connection) -> None:
        self.connection = connection

    async def __aenter__(self) -> asyncpg.Connection:
        return self.connection

    async def __aexit__(
        self,
        exc_type: Optional[type[BaseException]] = None,
        exc_value: Optional[BaseException] = None,
        traceback: Optional[TracebackType] = None,
    ) -> None:
        return None


class SingleConnectionPool:
    def __init__(self, connection: asyncpg.Connection) -> None:
        self.connection = connection

    def acquire(self) -> ConnectionLease:
        return ConnectionLease(self.connection)

    async def execute(self, query: str, *args: object) -> str:
        return await self.connection.execute(query, *args)

    async def fetch(self, query: str, *args: object) -> list[asyncpg.Record]:
        return await self.connection.fetch(query, *args)

    async def fetchrow(self, query: str, *args: object) -> asyncpg.Record | None:
        return await self.connection.fetchrow(query, *args)

    async def fetchval(self, query: str, *args: object) -> object | None:
        return await self.connection.fetchval(query, *args)


class RepositoryStore:
    def __init__(self, connection: asyncpg.Connection) -> None:
        self.pool = SingleConnectionPool(connection)

    def _pool(self) -> SingleConnectionPool:
        return self.pool


class ObservedConnection:
    def __init__(
        self,
        connection: ConnectionLike,
        plugin_lock_requested: asyncio.Event,
        artifact_scan_queries: list[str],
        artifact_lock_requested: asyncio.Event | None = None,
    ) -> None:
        self._connection = connection
        self._plugin_lock_requested = plugin_lock_requested
        self._artifact_scan_queries = artifact_scan_queries
        self._artifact_lock_requested = artifact_lock_requested

    def transaction(self) -> Transaction:
        return self._connection.transaction()

    async def fetch(self, query: str, *args: object) -> list[asyncpg.Record]:
        normalized = query.upper()
        if "SELECT ID" in normalized and "FROM PLUGIN_ARTIFACTS" in normalized:
            if "REVIEW_STATUS = ANY" in normalized:
                self._artifact_scan_queries.append(query)
        return await self._connection.fetch(query, *args)

    async def fetchrow(self, query: str, *args: object) -> asyncpg.Record | None:
        if query.strip().lower().startswith("select * from market_plugins where id=$1 for update"):
            self._plugin_lock_requested.set()
        return await self._connection.fetchrow(query, *args)

    async def fetchval(self, query: str, *args: object) -> object | None:
        if (
            self._artifact_lock_requested is not None
            and query.strip().lower().startswith("select review_status from plugin_artifacts")
            and "for update" in query.lower()
        ):
            self._artifact_lock_requested.set()
        return await self._connection.fetchval(query, *args)

    async def execute(self, query: str, *args: object) -> str:
        return await self._connection.execute(query, *args)


class ObservedAcquire:
    def __init__(
        self,
        lease: PoolAcquireContext,
        plugin_lock_requested: asyncio.Event,
        artifact_scan_queries: list[str],
        artifact_lock_requested: asyncio.Event | None = None,
    ) -> None:
        self._lease = lease
        self._plugin_lock_requested = plugin_lock_requested
        self._artifact_scan_queries = artifact_scan_queries
        self._artifact_lock_requested = artifact_lock_requested

    async def __aenter__(self) -> ObservedConnection:
        connection = await self._lease.__aenter__()
        assert isinstance(connection, (asyncpg.Connection, PoolConnectionProxy))
        return ObservedConnection(
            connection,
            self._plugin_lock_requested,
            self._artifact_scan_queries,
            self._artifact_lock_requested,
        )

    async def __aexit__(
        self,
        exc_type: Optional[type[BaseException]] = None,
        exc_value: Optional[BaseException] = None,
        traceback: Optional[TracebackType] = None,
    ) -> None:
        return await self._lease.__aexit__(exc_type, exc_value, traceback)


class ObservedPool:
    def __init__(
        self,
        pool: asyncpg.Pool,
        plugin_lock_requested: asyncio.Event,
        artifact_scan_queries: list[str],
        artifact_lock_requested: asyncio.Event | None = None,
    ) -> None:
        self._pool = pool
        self._plugin_lock_requested = plugin_lock_requested
        self._artifact_scan_queries = artifact_scan_queries
        self._artifact_lock_requested = artifact_lock_requested

    def acquire(self) -> ObservedAcquire:
        return ObservedAcquire(
            self._pool.acquire(),
            self._plugin_lock_requested,
            self._artifact_scan_queries,
            self._artifact_lock_requested,
        )


class PooledRepositoryStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    def _pool(self) -> asyncpg.Pool:
        return self.pool


def test_postgres_accepts_current_artifact_review_and_publication_statuses() -> None:
    async def scenario() -> None:
        connection, transaction = await begin_test_transaction(database_url())
        try:
            await seed_market(connection)
            repository = PgArtifactRepository(RepositoryStore(connection))
            artifact = await repository.create_artifact(artifact_payload("a"))
            for status in ReviewStatus:
                saved = await connection.fetchval(
                    "UPDATE plugin_artifacts SET review_status = $2 WHERE id = $1 "
                    "RETURNING review_status",
                    artifact["id"],
                    status.value,
                )
                assert saved == status.value
            for status in PublicationStatus:
                saved = await connection.fetchval(
                    "UPDATE plugin_artifacts SET publication_status = $2 WHERE id = $1 "
                    "RETURNING publication_status",
                    artifact["id"],
                    status.value,
                )
                assert saved == status.value
        finally:
            await transaction.rollback()
            await connection.close()

    asyncio.run(scenario())


def test_postgres_unlist_closes_review_and_cdn_state_in_one_transaction() -> None:
    asyncio.run(run_postgres_unlist_closeout_scenario(database_url()))


async def run_postgres_unlist_closeout_scenario(url: str) -> None:
    connection, transaction = await begin_test_transaction(url)
    try:
        await seed_market(connection)
        store = PgRedisMarketStore("postgresql://unused", "redis://unused", 60)
        setattr(store, "pool", SingleConnectionPool(connection))
        repository = PgArtifactRepository(store)
        await connection.execute(
            """UPDATE market_plugins
                  SET status='listed', metadata='{"cdn_enabled": true, "cdn_generation": 1}'::jsonb
                WHERE id='plugin-1'"""
        )
        await connection.execute(
            """INSERT INTO market_submissions (id, plugin_id, user_id, payload, status)
                 VALUES ('submission-unlist', 'plugin-1', 'owner-1', '{}'::jsonb, 'pending')"""
        )
        await connection.execute(
            """INSERT INTO review_policies (
                    id, version, schema_version, status, is_default, policy,
                    policy_sha256, created_by_user_id
                ) VALUES (
                    'policy-unlist', 'policy-unlist-v1', '1', 'draft', false, '{}'::jsonb,
                    $1, 'owner-1'
                )""",
            "a" * 64,
        )

        active_states = (
            ReviewStatus.QUARANTINED.value,
            ReviewStatus.PRECHECKING.value,
            ReviewStatus.SCANNING.value,
            ReviewStatus.PENDING_REVIEW.value,
            ReviewStatus.PROCESSING_FAILED.value,
        )
        active_ids: list[str] = []
        for index, state in enumerate(active_states, start=1):
            artifact = await repository.create_artifact(artifact_payload(str(index)))
            active_ids.append(artifact["id"])
            await connection.execute(
                "UPDATE plugin_artifacts SET review_status=$2 WHERE id=$1",
                artifact["id"],
                state,
            )
            await connection.execute(
                """INSERT INTO artifact_jobs (
                        id, artifact_id, type, status, payload, lease_owner,
                        lease_expires_at, idempotency_key
                    ) VALUES ($1, $2, 'precheck', 'running', '{}'::jsonb, 'worker-1',
                              now() + interval '5 minutes', $3)""",
                f"job-unlist-{index}",
                artifact["id"],
                f"job-unlist-{index}",
            )

        await connection.execute(
            """INSERT INTO review_runs (id, artifact_id, type, status, queued_at)
                 VALUES ('run-unlist', $1, 'runtime', 'running', now())""",
            active_ids[0],
        )
        await connection.execute(
            """INSERT INTO runtime_dispatches (
                    id, artifact_id, run_id, status, request, request_sha256,
                    lease_owner, lease_expires_at
                ) VALUES (
                    'dispatch-unlist', $1, 'run-unlist', 'running',
                    '{"schema_version":"1"}'::jsonb, $2, 'runner-1',
                    now() + interval '5 minutes'
                )""",
            active_ids[0],
            "b" * 64,
        )
        now = datetime.now(UTC)
        await connection.execute(
            """INSERT INTO external_review_requests (
                    request_id, artifact_id, attempt, reviewer_id, policy_version_id,
                    source_snapshot, target_snapshot, request_body, request_sha256,
                    phase, request_state, queue_deadline_at, deadline_at
                ) VALUES (
                    'external-unlist', $1, 1, 'reviewer-1', 'policy-unlist',
                    '{}'::jsonb, '{}'::jsonb, '{}'::bytea, $2,
                    'queued', 'active', $3, $4
                )""",
            active_ids[0],
            "c" * 64,
            now + timedelta(minutes=30),
            now + timedelta(minutes=35),
        )

        stable = await repository.create_artifact(artifact_payload("f"))
        await connection.execute(
            """UPDATE plugin_artifacts
                  SET review_status='approved', publication_status='published'
                WHERE id=$1""",
            stable["id"],
        )
        await connection.execute(
            """INSERT INTO artifact_jobs (
                    id, artifact_id, type, status, payload, idempotency_key
                ) VALUES
                    ('stable-revoke-job', $1, 'revoke', 'queued', '{}'::jsonb, 'stable-revoke-job'),
                    ('stable-cleanup-job', $1, 'cleanup_orphan', 'running', '{}'::jsonb, 'stable-cleanup-job')""",
            stable["id"],
        )
        await connection.execute(
            """UPDATE artifact_jobs
                  SET lease_owner='cleanup-worker', lease_expires_at=now() + interval '5 minutes'
                WHERE id='stable-cleanup-job'"""
        )
        rejected = await repository.create_artifact(artifact_payload("g"))
        await connection.execute(
            "UPDATE plugin_artifacts SET review_status='rejected' WHERE id=$1", rejected["id"]
        )

        await connection.execute(
            """INSERT INTO plugin_cdn_subscriptions (
                    plugin_id, "authorization", generation, requested_version, state,
                    lease_id, lease_until
                ) VALUES (
                    'plugin-1', '{}'::jsonb, 1, '1.0.0', 'running',
                    'subscription-lease', now() + interval '5 minutes'
                )"""
        )
        source_target = {
            "commit_sha": "d" * 40,
            "repo_external_id": "repo-1",
            "ref": "main",
        }
        for index, state in enumerate(
            ("awaiting_observation", "queued", "running", "error"), start=1
        ):
            await connection.execute(
                """INSERT INTO plugin_cdn_review_requests (
                        plugin_id, generation, requested_version, observed_version,
                        source_target, state, lease_id, lease_until
                    ) VALUES ($1, 1, $2, $3, $4::jsonb, $5, $6,
                              now() + interval '5 minutes')""",
                "plugin-1",
                f"1.{index}",
                f"v1.{index}",
                source_target if state != "awaiting_observation" else {},
                state,
                f"lease-{index}",
            )

        updated = await repository.unlist_plugin("plugin-1", "reviewer-1", "下架测试")
        assert updated is not None and updated["status"] == "unlisted"
        assert (
            await connection.fetchval(
                "SELECT status FROM market_submissions WHERE id='submission-unlist'"
            )
            == "unlisted"
        )
        active_review_statuses = await connection.fetchval(
            "SELECT array_agg(review_status) FROM plugin_artifacts WHERE id = ANY($1::text[])",
            active_ids,
        )
        assert set(active_review_statuses or []) == {ReviewStatus.WITHDRAWN.value}
        jobs = await connection.fetch(
            "SELECT status, lease_owner, lease_expires_at FROM artifact_jobs WHERE artifact_id = ANY($1::text[])",
            active_ids,
        )
        assert jobs and all(
            row["status"] == "cancelled"
            and row["lease_owner"] is None
            and row["lease_expires_at"] is None
            for row in jobs
        )
        stable_jobs = await connection.fetch(
            """SELECT id, type, status, lease_owner, lease_expires_at
                 FROM artifact_jobs WHERE id IN ('stable-revoke-job', 'stable-cleanup-job')"""
        )
        assert {
            (row["id"], row["type"], row["status"], row["lease_owner"]) for row in stable_jobs
        } == {
            ("stable-revoke-job", "revoke", "queued", None),
            ("stable-cleanup-job", "cleanup_orphan", "running", "cleanup-worker"),
        }
        (cancelled,) = await repository.list_review_runs(active_ids[0])
        assert (cancelled["status"], cancelled["error_code"]) == ("cancelled", "plugin_unlisted")
        late_run = await repository.complete_review_run(
            "run-unlist", {"status": "succeeded", "summary": "迟到的审查结果"}
        )
        assert late_run == cancelled
        assert await repository.list_review_runs(active_ids[0]) == [cancelled]
        dispatch = await connection.fetchrow(
            "SELECT status, error_code, lease_owner FROM runtime_dispatches WHERE id='dispatch-unlist'"
        )
        assert dispatch and (
            dispatch["status"],
            dispatch["error_code"],
            dispatch["lease_owner"],
        ) == (
            "cancelled",
            "plugin_unlisted",
            None,
        )
        request = await connection.fetchrow(
            """SELECT request_state, phase, terminal_status, terminal_reason, next_reconcile_at
                 FROM external_review_requests WHERE request_id='external-unlist'"""
        )
        assert request and (
            request["request_state"],
            request["phase"],
            request["terminal_status"],
            request["terminal_reason"],
            request["next_reconcile_at"],
        ) == ("cancelled", "cancelled", "cancelled", "plugin_unlisted", None)
        cdn_requests = await connection.fetch(
            """SELECT state, last_error_code, lease_id, lease_until
                 FROM plugin_cdn_review_requests WHERE plugin_id='plugin-1'"""
        )
        assert cdn_requests and all(
            row["state"] == "blocked"
            and row["last_error_code"] == "plugin_unlisted"
            and row["lease_id"] == ""
            and row["lease_until"] is None
            for row in cdn_requests
        )
        subscription = await connection.fetchrow(
            """SELECT state, last_error_code, lease_id, lease_until
                 FROM plugin_cdn_subscriptions WHERE plugin_id='plugin-1'"""
        )
        assert subscription and (
            subscription["state"],
            subscription["last_error_code"],
            subscription["lease_id"],
            subscription["lease_until"],
        ) == ("blocked", "plugin_unlisted", "", None)
        assert await repository.list_review_queue(review_status="", risk_level="") == []

        late = await repository.apply_external_review_report(
            request_id="external-unlist",
            attempt=1,
            sequence=1,
            status="completed",
            raw_body=b"{}",
            body_sha256="e" * 64,
            report={"artifact_id": active_ids[0], "policy_version_id": "policy-unlist"},
        )
        assert late["applied"] is False and late["reason"] == "stale_request"
        with pytest.raises(ValueError, match="artifact_not_reviewable"):
            await repository.enqueue_job(
                {
                    "artifact_id": active_ids[0],
                    "type": "precheck",
                    "idempotency_key": "late-unlist-job",
                }
            )
        await connection.execute(
            """INSERT INTO artifact_jobs (
                    id, artifact_id, type, status, payload, idempotency_key
                ) VALUES ('revoke-unlist-job', $1, 'revoke', 'queued', '{}'::jsonb,
                          'revoke-unlist-job')""",
            stable["id"],
        )
        claimed_revoke = await repository.claim_jobs("worker-3", 10, 60)
        assert {job["id"] for job in claimed_revoke} == {"stable-revoke-job", "revoke-unlist-job"}
        assert await repository.claim_jobs("worker-2", 10, 60) == []
        repeated = await repository.unlist_plugin("plugin-1", "reviewer-1", "重复下架")
        assert repeated is not None and repeated["status"] == "unlisted"
        preserved = await connection.fetchrow(
            "SELECT review_status, publication_status FROM plugin_artifacts WHERE id=$1",
            stable["id"],
        )
        assert preserved and (
            preserved["review_status"],
            preserved["publication_status"],
        ) == ("approved", "published")
    finally:
        await transaction.rollback()
        await connection.close()


def test_postgres_relisting_same_version_requeues_only_plugin_unlisted_cdn_review() -> None:
    asyncio.run(run_postgres_relisting_same_version_scenario(database_url()))


async def run_postgres_relisting_same_version_scenario(url: str) -> None:
    connection, transaction = await begin_test_transaction(url)
    try:
        await seed_market(connection)
        await connection.execute(
            """UPDATE market_plugins
                  SET status='listed', repo_version='v1.0.0',
                      metadata='{"cdn_enabled":true,"cdn_generation":1}'::jsonb
                WHERE id='plugin-1'"""
        )
        source_target = {
            "repo": "https://github.com/alice/astrbot_plugin_advanced",
            "kind": "default_branch",
            "ref": "main",
            "commit_sha": "a" * 40,
            "repo_external_id": "repo-1",
        }
        await connection.execute(
            """INSERT INTO plugin_cdn_subscriptions (
                    plugin_id, "authorization", generation, requested_version, state
                ) VALUES ('plugin-1', '{}'::jsonb, 1, '1.0.0', 'queued')"""
        )
        await connection.execute(
            """INSERT INTO plugin_cdn_review_requests (
                    plugin_id, generation, requested_version, observed_version,
                    source_target, state, last_error_code, available_at
                ) VALUES
                    ('plugin-1', 1, '1.0.0', 'v1.0.0', $1::jsonb, 'queued', '', now()),
                    ('plugin-1', 1, '2.0.0', 'v2.0.0', $1::jsonb, 'blocked',
                     'review_source_conflict', now()),
                    ('plugin-1', 1, '3.0.0', 'v3.0.0', $1::jsonb, 'blocked',
                     'archive_too_large', now())""",
            source_target,
        )

        store = PgRedisMarketStore("postgresql://unused", "redis://unused", 60)
        setattr(store, "pool", SingleConnectionPool(connection))
        repository = PgArtifactRepository(store)
        subscriptions = CdnSubscriptions(store, repository=repository)
        original = await repository.create_artifact(artifact_payload("a"))
        await connection.execute(
            "UPDATE plugin_cdn_subscriptions SET artifact_id=$1 WHERE plugin_id='plugin-1'",
            original["id"],
        )
        await connection.execute(
            """UPDATE plugin_cdn_review_requests
                  SET artifact_id=$1
                WHERE plugin_id='plugin-1' AND requested_version='1.0.0'""",
            original["id"],
        )
        await repository.unlist_plugin("plugin-1", "reviewer-1", "测试下架")
        blocked = await connection.fetchrow(
            """SELECT state, last_error_code, artifact_id
                 FROM plugin_cdn_review_requests
                WHERE plugin_id='plugin-1' AND requested_version='1.0.0'"""
        )
        assert blocked and (blocked["state"], blocked["last_error_code"]) == (
            "blocked",
            "plugin_unlisted",
        )
        assert blocked["artifact_id"] == original["id"]
        subscription_after_unlist = await connection.fetchrow(
            "SELECT artifact_id FROM plugin_cdn_subscriptions WHERE plugin_id='plugin-1'"
        )
        assert (
            subscription_after_unlist and subscription_after_unlist["artifact_id"] == original["id"]
        )
        withdrawn = await connection.fetchrow(
            "SELECT review_status FROM plugin_artifacts WHERE id=$1", original["id"]
        )
        assert withdrawn and withdrawn["review_status"] == ReviewStatus.WITHDRAWN.value

        await connection.execute("UPDATE market_plugins SET status='listed' WHERE id='plugin-1'")
        source = ReviewSource(
            "https://github.com/alice/astrbot_plugin_advanced",
            "default_branch",
            "main",
            "b" * 40,
            repo_external_id="repo-1",
        )
        for requested_version, error_code in (
            ("2.0.0", "review_source_conflict"),
            ("3.0.0", "archive_too_large"),
        ):
            await connection.execute(
                "UPDATE market_plugins SET repo_version=$2 WHERE id=$1",
                "plugin-1",
                f"v{requested_version}",
            )
            candidate = await store.get_plugin("plugin-1")
            assert candidate is not None
            await subscriptions.queue_version(candidate, source)
            still_blocked = await connection.fetchrow(
                """SELECT state, last_error_code
                     FROM plugin_cdn_review_requests
                    WHERE plugin_id='plugin-1' AND requested_version=$1""",
                requested_version,
            )
            assert still_blocked and (
                still_blocked["state"],
                still_blocked["last_error_code"],
            ) == ("blocked", error_code)

        await connection.execute(
            "UPDATE market_plugins SET repo_version='v1.0.0' WHERE id='plugin-1'"
        )
        relisted = await store.get_plugin("plugin-1")
        assert relisted is not None
        await subscriptions.queue_version(relisted, source)

        recovered = await connection.fetchrow(
            """SELECT generation, requested_version, state, last_error_code,
                       lease_id, lease_until, artifact_id
                 FROM plugin_cdn_review_requests
                WHERE plugin_id='plugin-1' AND requested_version='1.0.0'"""
        )
        assert recovered and (
            recovered["generation"],
            recovered["requested_version"],
            recovered["state"],
            recovered["last_error_code"],
            recovered["lease_id"],
            recovered["lease_until"],
        ) == (1, "1.0.0", "queued", "", "", None)
        assert recovered["artifact_id"] is None
        subscription_after_requeue = await connection.fetchrow(
            "SELECT requested_version, artifact_id "
            "FROM plugin_cdn_subscriptions WHERE plugin_id='plugin-1'"
        )
        assert subscription_after_requeue and (
            subscription_after_requeue["requested_version"],
            subscription_after_requeue["artifact_id"],
        ) == ("1.0.0", None)
        claims = await subscriptions.claim(10)
        assert (
            len(claims) == 1
            and claims[0]["requested_version"] == "1.0.0"
            and claims[0]["artifact_id"] is None
        )
        unchanged = await connection.fetch(
            """SELECT requested_version, state, last_error_code
                 FROM plugin_cdn_review_requests
                WHERE plugin_id='plugin-1' AND requested_version IN ('2.0.0', '3.0.0')
                ORDER BY requested_version"""
        )
        assert [
            (row["requested_version"], row["state"], row["last_error_code"]) for row in unchanged
        ] == [
            ("2.0.0", "blocked", "review_source_conflict"),
            ("3.0.0", "blocked", "archive_too_large"),
        ]
        await connection.executemany(
            """INSERT INTO plugin_cdn_review_requests (
                    plugin_id, generation, requested_version, observed_version,
                    source_target, state, last_error_code, available_at
                ) VALUES ($1, 1, $2, $3, $4::jsonb, $5, '', now())""",
            [
                ("plugin-1", "4.0.0", "v4.0.0", source_target, "queued"),
                ("plugin-1", "5.0.0", "v5.0.0", source_target, "submitted"),
            ],
        )
        await connection.execute(
            """UPDATE plugin_cdn_review_requests
                  SET artifact_id=$2
                WHERE plugin_id=$1 AND requested_version IN ('4.0.0', '5.0.0')""",
            "plugin-1",
            original["id"],
        )
        for requested_version, expected_state in (
            ("4.0.0", "queued"),
            ("5.0.0", "submitted"),
        ):
            await connection.execute(
                "UPDATE market_plugins SET repo_version=$2 WHERE id=$1",
                "plugin-1",
                f"v{requested_version}",
            )
            candidate = await store.get_plugin("plugin-1")
            assert candidate is not None
            await subscriptions.queue_version(candidate, source)
            ordinary = await connection.fetchrow(
                """SELECT state, artifact_id
                     FROM plugin_cdn_review_requests
                    WHERE plugin_id='plugin-1' AND requested_version=$1""",
                requested_version,
            )
            assert ordinary and (ordinary["state"], ordinary["artifact_id"]) == (
                expected_state,
                original["id"],
            )
            current_subscription = await connection.fetchrow(
                """SELECT requested_version, artifact_id
                     FROM plugin_cdn_subscriptions WHERE plugin_id='plugin-1'"""
            )
            assert current_subscription and (
                current_subscription["requested_version"],
                current_subscription["artifact_id"],
            ) == (requested_version, original["id"])
    finally:
        await transaction.rollback()
        await connection.close()


def test_postgres_resubmits_same_withdrawn_archive_after_relisting() -> None:
    asyncio.run(run_postgres_resubmits_same_withdrawn_archive_scenario(database_url()))


async def run_postgres_resubmits_same_withdrawn_archive_scenario(url: str) -> None:
    connection, transaction = await begin_test_transaction(url)
    try:
        await seed_market(connection)
        await connection.execute(
            """UPDATE market_plugins
                  SET status='listed',
                      metadata='{"cdn_enabled":true,"cdn_generation":1,"cdn_whitelist":false}'::jsonb
                WHERE id='plugin-1'"""
        )
        store = PgRedisMarketStore("postgresql://unused", "redis://unused", 60)
        setattr(store, "pool", SingleConnectionPool(connection))
        repository = PgArtifactRepository(store)
        original_payload = artifact_payload("a")
        original_payload["id"] = "artifact-old-archive"
        original_payload["submitted_by_snapshot"] = {
            "github_login": "alice",
            "repository_authorization": {"binding_generation": 1},
            "review_snapshot": {"package_version": "1.0.0", "cdn_generation": 1},
        }
        original = await repository.create_artifact(original_payload, submission_generation=1)

        await repository.unlist_plugin("plugin-1", "reviewer-1", "下架后重新审查")
        withdrawn = await repository.get_artifact(original["id"])
        assert withdrawn is not None and withdrawn["review_status"] == ReviewStatus.WITHDRAWN.value
        assert withdrawn["submitted_by_snapshot"]["withdrawal"]["reason"] == "plugin_unlisted"
        await connection.execute(
            "UPDATE plugin_artifacts SET submitted_by_snapshot = submitted_by_snapshot - 'withdrawal' "
            "WHERE id=$1",
            original["id"],
        )

        with pytest.raises(PrecheckError) as exc_info:
            await repository.create_artifact(
                {
                    **original_payload,
                    "id": "artifact-unlisted",
                    "quarantine_key": "artifacts/artifact-unlisted/source.zip",
                },
                submission_generation=2,
            )
        assert exc_info.value.code == "plugin_unlisted"

        await connection.execute(
            """UPDATE market_plugins
                  SET status='listed',
                      metadata='{"cdn_enabled":true,"cdn_generation":2,"cdn_whitelist":false}'::jsonb
                WHERE id='plugin-1'"""
        )
        with pytest.raises(PrecheckError) as exc_info:
            await repository.create_artifact(
                {
                    **original_payload,
                    "id": "artifact-git-no-package-version",
                    "source_type": "github",
                    "source_ref": "trunk",
                    "source_commit_sha": "a" * 40,
                    "submitted_by_snapshot": {
                        **original_payload["submitted_by_snapshot"],
                        "repository_authorization": {"binding_generation": 2},
                        "review_snapshot": {
                            **original_payload["submitted_by_snapshot"]["review_snapshot"],
                            "package_version": "",
                            "cdn_generation": 2,
                        },
                    },
                },
                submission_generation=2,
            )
        assert exc_info.value.code == "review_source_conflict"

        with pytest.raises(PrecheckError) as exc_info:
            await repository.create_artifact(
                {
                    **original_payload,
                    "id": "artifact-git-reuse",
                    "source_type": "github",
                    "source_ref": "trunk",
                    "source_commit_sha": "a" * 40,
                    "submitted_by_snapshot": {
                        **original_payload["submitted_by_snapshot"],
                        "review_snapshot": {
                            **original_payload["submitted_by_snapshot"]["review_snapshot"],
                            "cdn_generation": 2,
                        },
                    },
                },
                submission_generation=2,
            )
        assert exc_info.value.code == "review_source_conflict"
        assert "相同 ZIP" in str(exc_info.value)

        resubmission_payload = {
            **original_payload,
            "id": "artifact-new-archive",
            "quarantine_key": "artifacts/artifact-new-archive/source.zip",
            "submitted_by_snapshot": {
                **original_payload["submitted_by_snapshot"],
                "repository_authorization": {"binding_generation": 2},
                "review_snapshot": {"package_version": "1.0.0", "cdn_generation": 2},
            },
        }
        resubmitted = await repository.create_artifact(
            resubmission_payload, submission_generation=2
        )
        assert resubmitted["id"] != original["id"]
        assert resubmitted["review_status"] == ReviewStatus.QUARANTINED.value
        assert resubmitted["archive_sha256"] == original["archive_sha256"]
        assert resubmitted["archive_root_id"] == original["id"]
        assert resubmitted["quarantine_key"] == original["quarantine_key"]
        (precheck,) = await repository.list_artifact_jobs(resubmitted["id"])
        assert (precheck["type"], precheck["status"]) == ("precheck", "queued")

        still_withdrawn = await repository.get_artifact(original["id"])
        assert still_withdrawn is not None
        assert still_withdrawn["review_status"] == ReviewStatus.WITHDRAWN.value

        terminal_payload = artifact_payload("b")
        terminal_payload["id"] = "artifact-terminal"
        terminal = await repository.create_artifact(terminal_payload)
        await connection.execute(
            "UPDATE plugin_artifacts SET review_status='rejected' WHERE id=$1", terminal["id"]
        )
        repeated = await repository.create_artifact(
            {
                **terminal_payload,
                "id": "artifact-terminal-repeated",
                "quarantine_key": "artifacts/artifact-terminal-repeated/source.zip",
            },
            submission_generation=1,
        )
        assert repeated["id"] == terminal["id"]
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM plugin_artifacts WHERE plugin_id='plugin-1'"
            )
            == 3
        )
    finally:
        await transaction.rollback()
        await connection.close()


def test_advanced_repository_constraints_and_leases_against_postgres() -> None:
    asyncio.run(run_advanced_repository_scenario(database_url()))


def test_diff_service_tree_binding_against_postgres(tmp_path: Path) -> None:
    asyncio.run(run_diff_service_scenario(database_url(), tmp_path))


def test_artifact_graph_and_external_review_against_postgres() -> None:
    asyncio.run(run_artifact_graph_and_external_review_scenario(database_url()))


def test_review_policy_lifecycle_against_postgres() -> None:
    asyncio.run(run_review_policy_lifecycle_scenario(database_url()))


def test_concurrent_review_policy_activation_against_postgres() -> None:
    asyncio.run(run_concurrent_review_policy_activation_scenario())


def test_concurrent_auto_approve_is_atomic_against_postgres() -> None:
    asyncio.run(run_concurrent_auto_approve_scenario())


def test_concurrent_comment_events_and_decision_are_atomic_against_postgres() -> None:
    asyncio.run(run_concurrent_comment_scenario())


def test_category_precedence_and_concurrency_against_postgres() -> None:
    asyncio.run(run_category_precedence_scenario())


def test_history_projection_and_emergency_revoke_against_postgres() -> None:
    asyncio.run(run_history_revoke_scenario(database_url()))


def test_review_observability_heartbeat_and_metrics_against_postgres() -> None:
    asyncio.run(run_review_observability_scenario(database_url()))


async def run_review_observability_scenario(url: str) -> None:
    connection, transaction = await begin_test_transaction(url)
    try:
        await seed_market(connection)
        repository = PgArtifactRepository(RepositoryStore(connection))
        now = datetime.now(UTC)
        artifact_heartbeat = await repository.upsert_review_worker_heartbeat(
            worker_kind="artifact_worker",
            worker_id="artifact-worker-1",
            components={
                "artifact_worker": {
                    "ready": True,
                    "reason": "",
                    "version": "artifact-worker-v1",
                    "data_updated_at": "",
                }
            },
            ttl_seconds=30,
            capacity=4,
            active_count=1,
        )
        external_heartbeat = await repository.upsert_review_worker_heartbeat(
            worker_kind="external_reviewer",
            worker_id="reviewer-1",
            components={
                "reviewer": {
                    "ready": True,
                    "reason": "",
                    "version": "reviewer-v1",
                    "data_updated_at": "",
                },
                "runtime": {
                    "ready": True,
                    "reason": "",
                    "version": "runtime-v1",
                    "data_updated_at": "",
                },
            },
            ttl_seconds=30,
            capacity=4,
            active_count=1,
            queue_length=3,
            sampled_at=now.isoformat(),
            heartbeat_id="hb-pg-1",
        )
        runtime_heartbeat = await repository.upsert_review_worker_heartbeat(
            worker_kind="runtime_runner",
            worker_id="runtime-runner-1",
            components={
                "runtime": {
                    "ready": True,
                    "reason": "",
                    "version": "runtime-runner-v1",
                    "data_updated_at": "",
                }
            },
            ttl_seconds=30,
            capacity=2,
            active_count=0,
        )
        assert artifact_heartbeat["worker_kind"] == "artifact_worker"
        assert external_heartbeat["applied"] is True
        assert runtime_heartbeat["worker_kind"] == "runtime_runner"
        heartbeats = await repository.list_review_worker_heartbeats()
        assert {(item["worker_kind"], item["live"]) for item in heartbeats} == {
            ("artifact_worker", True),
            ("external_reviewer", True),
            ("runtime_runner", True),
        }

        artifact = await repository.create_artifact(artifact_payload("o"))
        await connection.execute(
            "UPDATE plugin_artifacts SET review_status = 'pending_review' WHERE id = $1",
            artifact["id"],
        )
        run = await repository.create_review_run(
            {
                "artifact_id": artifact["id"],
                "type": "diff",
                "status": "running",
                "idempotency_key": "observability-run",
            }
        )
        await repository.complete_review_run(
            run["id"],
            {
                "status": "failed",
                "summary": "Diff stage failed",
                "error_code": "diff_build_failed",
            },
        )
        job = await repository.enqueue_job(
            {
                "artifact_id": artifact["id"],
                "type": "diff_graph",
                "stage_name": "diff",
                "payload": {"stage": "diff"},
                "available_at": datetime.now(UTC).isoformat(),
                "idempotency_key": "observability-job",
            }
        )
        # ISO 字符串 available_at 必须被接受并归一化为时间戳
        assert datetime.fromisoformat(str(job["available_at"]).replace("Z", "+00:00"))

        snapshot = await repository.get_review_observability_snapshot(
            datetime.now(UTC) - timedelta(hours=24)
        )
        assert snapshot["oldest_queued_at"] is None
        assert snapshot["queue"] == [{"type": "diff_graph", "status": "queued", "count": 1}]
        assert snapshot["stages"][0]["type"] == "diff"
        assert snapshot["stages"][0]["failure_count"] == 1
        assert snapshot["manual_wait"]["waiting_count"] == 1
    finally:
        await transaction.rollback()
        await connection.close()


async def run_history_revoke_scenario(url: str) -> None:
    connection, transaction = await begin_test_transaction(url)
    try:
        await seed_market(connection)
        await connection.execute(
            "UPDATE market_plugins SET repo_version = 'v1.0.0' WHERE id = 'plugin-1'"
        )
        repository = PgArtifactRepository(RepositoryStore(connection))
        stable = await repository.create_artifact(
            {**artifact_payload("8"), "tree_sha256": "8" * 64}
        )
        await connection.execute(
            "UPDATE plugin_artifacts SET review_status='approved' WHERE id=$1", stable["id"]
        )
        await repository.transition_publication_status(
            stable["id"], PublicationStatus.PUBLISHING.value
        )
        stable = await repository.publish_artifact(
            stable["id"],
            expected_artifact=stable,
            published_key="owner-1/advanced/v1.0.0/plugin.zip",
            download_url="https://cdn.example.test/owner-1/advanced/v1.0.0/plugin.zip",
        )
        assert stable is not None

        candidate_payload = artifact_payload("9")
        candidate_payload["base_artifact_id"] = stable["id"]
        candidate = await repository.create_artifact(candidate_payload)
        run = await repository.create_review_run(
            {
                "artifact_id": candidate["id"],
                "type": "static",
                "status": "succeeded",
                "tool_name": "scanner",
                "tool_version": "1.0.0",
                "ruleset_version": "rules-v1",
                "idempotency_key": "postgres-history-run",
            }
        )
        finding = (
            await repository.replace_findings(
                candidate["id"],
                run["id"],
                [
                    {
                        "fingerprint": "postgres-critical",
                        "rule_id": "critical-rule",
                        "severity": "critical",
                        "message": "critical issue",
                        "source": "static",
                        "deterministic": True,
                    }
                ],
            )
        )[0]
        reviewer = {"id": "reviewer-1", "internal_username": "Reviewer"}
        correlation = {"stable_artifact_id": stable["id"], "kind": "fingerprint"}
        finding_link = {
            "expected_version": 1,
            "candidate_artifact_id": candidate["id"],
            "finding_id": finding["id"],
            "status": "open",
            "correlation": correlation,
            "affects_current_release": True,
            "actor_user_id": "reviewer-1",
            "actor_nickname": "Reviewer",
            "actor_source": "user",
            "reason": "Confirmed stable impact",
            "metadata": {"request_fingerprint": "a" * 64},
            "expected_finding": {
                "fingerprint": finding["fingerprint"],
                "run_id": finding["run_id"],
                "rule_id": finding["rule_id"],
                "source": finding["source"],
                "deterministic": finding["deterministic"],
                "severity": finding["severity"],
                "status": finding["status"],
                "file_path": finding.get("file_path"),
                "file_sha256": finding.get("file_sha256"),
                "correlation": dict(finding.get("correlation") or {}),
            },
            "idempotency_key": "postgres-finding-link",
        }
        metadata = {
            "emergency": True,
            "candidate_artifact_id": candidate["id"],
            "finding_id": finding["id"],
            "stable_risk": correlation,
        }
        notification = {
            "event_type": "artifact_stable_risk_revoking",
            "aggregate_type": "artifact",
            "aggregate_id": stable["id"],
            "recipient_user_id": "owner-1",
            "payload": {
                "artifact_id": stable["id"],
                "plugin_id": "plugin-1",
                "candidate_artifact_id": candidate["id"],
                "finding_id": finding["id"],
                "correlation_kind": "fingerprint",
                "emergency": True,
                "reason": "Confirmed stable impact",
            },
            "dedupe_key": "postgres-stable-risk-notification",
        }
        revoking = await repository.request_revoke_artifact(
            stable["id"],
            reason="Confirmed stable impact",
            reviewer=reviewer,
            idempotency_key="postgres-emergency-revoke",
            source="admin",
            input_fingerprints=[finding["fingerprint"]],
            metadata=metadata,
            finding_link=finding_link,
            notification=notification,
        )
        repeated = await repository.request_revoke_artifact(
            stable["id"],
            reason="Confirmed stable impact",
            reviewer=reviewer,
            idempotency_key="postgres-emergency-revoke",
            source="admin",
            input_fingerprints=[finding["fingerprint"]],
            metadata=metadata,
            finding_link=finding_link,
            notification=notification,
        )
        assert revoking and repeated
        assert revoking["publication_status"] == PublicationStatus.REVOKING.value
        with pytest.raises(ValueError, match=ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value):
            await repository.request_revoke_artifact(
                stable["id"],
                reason="Changed reason",
                reviewer=reviewer,
                idempotency_key="postgres-emergency-revoke",
                source="admin",
                input_fingerprints=[finding["fingerprint"]],
                metadata=metadata,
                finding_link=finding_link,
                notification=notification,
            )

        history_service = ReviewHistoryService(repository)
        first_page = await history_service.list(candidate, limit=2, cursor="")
        second_page = await history_service.list(
            candidate,
            limit=20,
            cursor=first_page["next_cursor"] or "",
        )
        history = first_page["items"] + second_page["items"]
        assert first_page["has_more"] is True
        assert {item["type"] for item in history} >= {
            "artifact_submitted",
            "run",
            "finding",
            "finding_event",
        }
        assert len({(item["type"], item["id"]) for item in history}) == len(history)

        plugin = await connection.fetchrow(
            "SELECT status, current_artifact_id FROM market_plugins WHERE id = 'plugin-1'"
        )
        job = await connection.fetchrow(
            "SELECT payload FROM artifact_jobs WHERE idempotency_key = 'postgres-emergency-revoke'"
        )
        decision = await connection.fetchrow(
            "SELECT metadata, input_fingerprints FROM review_decisions "
            "WHERE idempotency_key = 'postgres-emergency-revoke'"
        )
        linked = await connection.fetchrow(
            "SELECT version, affects_current_release, correlation FROM review_findings "
            "WHERE id = $1",
            finding["id"],
        )
        outbox = await connection.fetchrow(
            "SELECT * FROM outbox_events WHERE dedupe_key = 'postgres-stable-risk-notification'"
        )
        assert plugin and plugin["status"] == "unlisted"
        assert plugin["current_artifact_id"] == stable["id"]
        assert job and dict(job["payload"])["finding_id"] == finding["id"]
        assert decision and dict(decision["metadata"]) == metadata
        assert list(decision["input_fingerprints"]) == [finding["fingerprint"]]
        assert linked and linked["version"] == 2 and linked["affects_current_release"] is True
        assert dict(linked["correlation"]) == correlation
        assert outbox and outbox["event_type"] == "artifact_stable_risk_revoking"
    finally:
        await transaction.rollback()
        await connection.close()


async def run_category_precedence_scenario() -> None:
    async with (
        isolated_database() as url,
        pg_connection(url) as control,
        asyncpg.create_pool(url, min_size=2, max_size=4, init=_configure_json_codec) as pool,
    ):
        await _configure_json_codec(control)
        await seed_market(control)
        await control.execute(
            """
            UPDATE market_plugins
               SET category = 'other',
                   category_source = 'user',
                   metadata = jsonb_set(metadata, '{category_explicit}', 'false'::jsonb)
             WHERE id = 'plugin-1'
            """
        )
        repository = PgArtifactRepository(PooledRepositoryStore(pool))
        artifact = await repository.create_artifact(artifact_payload("7"))
        await repository.transition_review_status(artifact["id"], "prechecking")
        artifact = await repository.transition_review_status(artifact["id"], "scanning")
        assert artifact is not None

        low = await repository.apply_category_suggestion(
            artifact["id"],
            suggested_category="entertainment",
            confidence=0.5,
            reason="Low confidence",
            minimum_confidence=0.8,
        )
        high = await repository.apply_category_suggestion(
            artifact["id"],
            suggested_category="utility",
            confidence=0.95,
            reason="High confidence",
            minimum_confidence=0.8,
        )
        assert low and low["category_applied"] is False
        assert high and high["category_applied"] is True
        assert high["category"] == "utility"
        assert high["category_source"] == "ai"

        async def ai_update(index: int) -> dict[str, Any] | None:
            return await repository.apply_category_suggestion(
                artifact["id"],
                suggested_category="integration",
                confidence=0.99,
                reason=f"Concurrent AI suggestion {index}",
                minimum_confidence=0.8,
            )

        async def human_update(index: int) -> None:
            async with pool.acquire() as connection:
                await connection.execute(
                    """
                    UPDATE market_plugins
                       SET category = 'productivity',
                           category_source = 'user',
                           metadata = jsonb_set(
                               metadata,
                               '{category_explicit}',
                               'true'::jsonb
                           ),
                           updated_at = now()
                     WHERE id = 'plugin-1'
                    """
                )

        for index in range(12):
            await control.execute(
                """
                UPDATE market_plugins
                   SET category = 'other',
                       category_source = 'user',
                       metadata = jsonb_set(
                           metadata,
                           '{category_explicit}',
                           'false'::jsonb
                       )
                 WHERE id = 'plugin-1'
                """
            )
            await asyncio.gather(ai_update(index), human_update(index))
            current = await control.fetchrow(
                """
                SELECT category, category_source, suggested_category,
                       category_confidence, category_reason
                  FROM market_plugins
                 WHERE id = 'plugin-1'
                """
            )
            assert current
            assert current["category"] == "productivity"
            assert current["category_source"] == "user"
            assert current["suggested_category"] == "integration"
            assert float(current["category_confidence"]) == 0.99

        await control.execute(
            """
            UPDATE market_plugins
               SET category = 'integration',
                   category_source = 'reviewer',
                   metadata = jsonb_set(
                       metadata,
                       '{category_explicit}',
                       '"broken"'::jsonb
                   )
             WHERE id = 'plugin-1'
            """
        )
        state = await repository.get_artifact_category_state(artifact["id"])
        protected = await repository.apply_category_suggestion(
            artifact["id"],
            suggested_category="ai_context",
            confidence=1.0,
            reason="Reviewer category must win",
            minimum_confidence=0.8,
        )
        assert state and state["category_explicit"] is True
        assert protected and protected["category_applied"] is False
        assert protected["category"] == "integration"
        assert protected["category_source"] == "reviewer"
        stored_artifact = await repository.get_artifact(artifact["id"])
        assert stored_artifact and stored_artifact["suggested_category"] == "ai_context"


async def run_concurrent_review_policy_activation_scenario() -> None:
    async with (
        isolated_database() as url,
        pg_connection(url) as control,
        asyncpg.create_pool(url, min_size=2, max_size=4, init=_configure_json_codec) as pool,
    ):
        await _configure_json_codec(control)
        await seed_market(control)
        repository = PgArtifactRepository(PooledRepositoryStore(pool))
        service = ReviewPolicyService(repository)
        actor = {
            "id": "reviewer-1",
            "role": "core_admin",
            "github_login": "reviewer",
        }
        base = await service.create_draft(
            version="concurrent-base",
            policy=review_policy_payload("4.26.5"),
            actor=actor,
            request_id="concurrent-base-create",
            idempotency_key="concurrent-base-create",
        )
        base = await service.activate(
            base["id"],
            actor=actor,
            request_id="concurrent-base-activate",
            idempotency_key="concurrent-base-activate",
            reason="Concurrent activation base",
        )
        repeated_base = await service.activate(
            base["id"],
            actor=actor,
            request_id="concurrent-base-activate",
            idempotency_key="concurrent-base-activate",
            reason="Concurrent activation base",
        )
        assert repeated_base["id"] == base["id"]
        async with pool.acquire() as connection:
            base_notifications = await connection.fetch(
                "SELECT event_type, aggregate_id, payload FROM outbox_events"
            )
        assert len(base_notifications) == 1
        assert base_notifications[0]["event_type"] == "review_policy_activated"
        assert base_notifications[0]["aggregate_id"] == base["id"]
        assert dict(base_notifications[0]["payload"])["version"] == "concurrent-base"

        candidates: list[dict[str, Any]] = []
        for index, version in enumerate(("4.27.0", "4.28.0"), start=1):
            candidate = await service.create_draft(
                version=f"concurrent-candidate-{index}",
                policy=review_policy_payload(version),
                actor=actor,
                request_id=f"concurrent-candidate-create-{index}",
                idempotency_key=f"concurrent-candidate-create-{index}",
            )
            candidate = await service.validate_draft(
                candidate["id"],
                actor=actor,
                request_id=f"concurrent-candidate-validate-{index}",
                idempotency_key=f"concurrent-candidate-validate-{index}",
            )
            candidates.append(candidate)

        async def activate(candidate: dict[str, Any], index: int) -> dict[str, Any] | None:
            return await repository.transition_review_policy(
                candidate["id"],
                action="activate",
                expected_policy_sha256=candidate["policy_sha256"],
                expected_active_policy_id=base["id"],
                validation_summary=None,
                event={
                    "action": "activate",
                    "actor_user_id": actor["id"],
                    "actor_nickname": actor["github_login"],
                    "reason": "Concurrent PostgreSQL activation",
                    "request_id": f"concurrent-activate-{index}",
                    "base_version": base["version"],
                    "diff": {"redacted": True},
                    "idempotency_key": f"concurrent-activate-{index}",
                },
            )

        results = await asyncio.gather(
            *(activate(candidate, index) for index, candidate in enumerate(candidates)),
            return_exceptions=True,
        )
        assert sum(isinstance(result, dict) for result in results) == 1
        conflicts = [result for result in results if isinstance(result, ValueError)]
        assert len(conflicts) == 1
        assert str(conflicts[0]) == ArtifactErrorCode.REVIEW_POLICY_ACTIVATION_CONFLICT.value
        async with pool.acquire() as connection:
            assert (
                await connection.fetchval(
                    "SELECT count(*) FROM review_policies WHERE status = 'active' AND is_default"
                )
                == 1
            )
            assert (
                await connection.fetchval(
                    "SELECT count(*) FROM outbox_events WHERE event_type = 'review_policy_activated'"
                )
                == 2
            )


async def run_concurrent_auto_approve_scenario() -> None:
    async with (
        isolated_database() as url,
        pg_connection(url) as control,
        asyncpg.create_pool(url, min_size=2, max_size=8, init=_configure_json_codec) as pool,
    ):
        await _configure_json_codec(control)
        await seed_market(control)
        await control.execute(
            "UPDATE market_plugins SET repo_version = 'v1.0.0' WHERE id = 'plugin-1'"
        )
        repository = PgArtifactRepository(PooledRepositoryStore(pool))
        service = ReviewPolicyService(repository)
        actor = {
            "id": "reviewer-1",
            "role": "core_admin",
            "github_login": "reviewer",
        }
        policy_payload = review_policy_payload("4.26.5")
        policy_payload["routing"]["auto_approve"] = True
        policy = await service.create_draft(
            version="auto-approve-concurrency-v1",
            policy=policy_payload,
            actor=actor,
            request_id="auto-approve-policy-create",
            idempotency_key="auto-approve-policy-create",
        )
        policy = await service.activate(
            policy["id"],
            actor=actor,
            request_id="auto-approve-policy-activate",
            idempotency_key="auto-approve-policy-activate",
            reason="Enable concurrent auto approve test",
        )
        artifact = await repository.create_artifact(
            {**artifact_payload("8"), "tree_sha256": "8" * 64}
        )
        artifact = await repository.snapshot_active_review_policy(artifact["id"])
        assert artifact and artifact["policy_version_id"] == policy["id"]
        await repository.transition_review_status(artifact["id"], "prechecking")
        artifact = await repository.transition_review_status(artifact["id"], "scanning")
        assert artifact is not None

        runs = []
        for run_type in ("static", "runtime", "dependency"):
            runs.append(
                await repository.create_review_run(
                    {
                        "artifact_id": artifact["id"],
                        "type": run_type,
                        "status": "succeeded",
                        "tool_name": run_type,
                        "tool_version": "test-v1",
                        "policy_version_id": policy["id"],
                        "idempotency_key": f"auto-approve-{run_type}-run",
                        "coverage": {
                            "outcome": "completed",
                            "stage_name": run_type,
                            "complete": True,
                        },
                    }
                )
            )
        run_ids = [str(run["id"]) for run in runs]

        async def approve() -> dict[str, Any] | None:
            return await repository.auto_approve_artifact(
                artifact["id"],
                reason="All deterministic review gates passed",
                expected_archive_sha256=artifact["archive_sha256"],
                expected_version="v1.0.0",
                idempotency_key="postgres-auto-approve-once",
                policy_version_id=policy["id"],
                input_run_ids=run_ids,
                input_fingerprints=[],
                coverage_sha256="9" * 64,
                metadata={"routing": {"route": "auto_approve"}},
                risk_level="none",
            )

        results = await asyncio.gather(*(approve() for _ in range(12)))
        assert all(result and result["review_status"] == "approved" for result in results)
        async with pool.acquire() as connection:
            assert (
                await connection.fetchval(
                    "SELECT count(*) FROM review_decisions WHERE artifact_id = $1",
                    artifact["id"],
                )
                == 1
            )
            assert (
                await connection.fetchval(
                    "SELECT count(*) FROM artifact_jobs WHERE artifact_id = $1 AND type = 'publish'",
                    artifact["id"],
                )
                == 1
            )

        conflict_artifact = await repository.create_artifact(
            {
                **artifact_payload("9"),
                "version": "v1.1.0",
                "normalized_version": "1.1.0",
                "tree_sha256": "9" * 64,
            }
        )
        conflict_artifact = await repository.snapshot_active_review_policy(conflict_artifact["id"])
        assert conflict_artifact is not None
        await repository.transition_review_status(conflict_artifact["id"], "prechecking")
        conflict_artifact = await repository.transition_review_status(
            conflict_artifact["id"], "scanning"
        )
        assert conflict_artifact is not None
        conflict_run = await repository.create_review_run(
            {
                "artifact_id": conflict_artifact["id"],
                "type": "static",
                "status": "succeeded",
                "policy_version_id": policy["id"],
                "idempotency_key": "auto-approve-conflict-static-run",
            }
        )
        async with pool.acquire() as connection:
            await connection.execute(
                """
                INSERT INTO artifact_jobs (
                    id, artifact_id, type, idempotency_key, policy_version_id
                )
                VALUES ($1, $2, 'diff_graph', $3, $4)
                """,
                "conflicting-publish-job",
                conflict_artifact["id"],
                f"publish:{conflict_artifact['id']}",
                policy["id"],
            )
        with pytest.raises(ValueError, match=ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value):
            await repository.auto_approve_artifact(
                conflict_artifact["id"],
                reason="Conflicting publish job must roll back",
                expected_archive_sha256=conflict_artifact["archive_sha256"],
                expected_version=conflict_artifact["version"],
                idempotency_key="postgres-auto-approve-conflict",
                policy_version_id=policy["id"],
                input_run_ids=[str(conflict_run["id"])],
                input_fingerprints=[],
                coverage_sha256="8" * 64,
                metadata={"routing": {"route": "auto_approve"}},
                risk_level="none",
            )
        unchanged = await repository.get_artifact(conflict_artifact["id"])
        assert unchanged and unchanged["review_status"] == "scanning"
        assert await repository.list_review_decisions(conflict_artifact["id"]) == []


async def run_concurrent_comment_scenario() -> None:
    async with (
        isolated_database() as url,
        pg_connection(url) as control,
        asyncpg.create_pool(url, min_size=2, max_size=6, init=_configure_json_codec) as pool,
    ):
        await _configure_json_codec(control)
        await seed_market(control)
        repository = PgArtifactRepository(PooledRepositoryStore(pool))
        artifact = await repository.create_artifact(artifact_payload("c"))
        await control.execute(
            """
            INSERT INTO artifact_files (
                id, artifact_id, path, language, mime_type, sha256,
                size_bytes, line_count, is_text, content_key
            )
            VALUES (
                'comment-file', $1, 'main.py', 'python', 'text/x-python',
                $2, 10, 1, true, 'artifacts/comment/content.txt'
            )
            """,
            artifact["id"],
            "d" * 64,
        )
        await repository.transition_review_status(artifact["id"], "prechecking")
        await repository.transition_review_status(artifact["id"], "scanning")
        await repository.transition_review_status(artifact["id"], "pending_review")
        thread = await repository.create_review_comment(
            {
                "artifact_id": artifact["id"],
                "file_id": "comment-file",
                "file_path": "main.py",
                "file_sha256": "d" * 64,
                "side": "current",
                "line_start": 1,
                "line_end": 1,
                "body": "Concurrent review",
                "reviewer_user_id": "reviewer-1",
                "reviewer_nickname": "Reviewer",
                "reviewer_role": "admin",
                "idempotency_key": "concurrent-comment-create",
            }
        )

        async def reply(marker: str) -> dict[str, Any] | None:
            return await repository.append_review_comment_event(
                thread["id"],
                {
                    "type": "reply",
                    "body": marker,
                    "actor_user_id": "owner-1",
                    "actor_nickname": "Alice",
                    "actor_role": "author",
                    "expected_version": 1,
                    "idempotency_key": f"concurrent-comment-{marker}",
                },
            )

        replies = await asyncio.gather(reply("a"), reply("b"), return_exceptions=True)
        assert sum(isinstance(result, dict) for result in replies) == 1
        conflicts = [result for result in replies if isinstance(result, ValueError)]
        assert len(conflicts) == 1
        assert str(conflicts[0]) == ArtifactErrorCode.COMMENT_VERSION_CONFLICT.value

        async def create_late_comment() -> dict[str, Any]:
            return await repository.create_review_comment(
                {
                    "artifact_id": artifact["id"],
                    "file_id": "comment-file",
                    "file_path": "main.py",
                    "file_sha256": "d" * 64,
                    "side": "current",
                    "line_start": 1,
                    "line_end": 1,
                    "body": "Decision race",
                    "reviewer_user_id": "reviewer-1",
                    "reviewer_nickname": "Reviewer",
                    "reviewer_role": "admin",
                    "idempotency_key": "concurrent-comment-decision-race",
                }
            )

        async def decide() -> dict[str, Any] | None:
            return await repository.decide_artifact(
                artifact["id"],
                action="request_changes",
                target_status="changes_requested",
                reason="Concurrent decision",
                reviewer={"id": "reviewer-1", "internal_username": "reviewer"},
                idempotency_key="concurrent-comment-decision",
            )

        race = await asyncio.gather(create_late_comment(), decide(), return_exceptions=True)
        assert any(isinstance(result, dict) for result in race)
        stored = await repository.get_artifact(artifact["id"])
        assert stored and stored["review_status"] == "changes_requested"
        async with pool.acquire() as connection:
            assert (
                await connection.fetchval(
                    """
                    SELECT count(*) FROM review_comments
                     WHERE artifact_id = $1 AND locked_at IS NULL
                    """,
                    artifact["id"],
                )
                == 0
            )


async def _configure_json_codec(connection: asyncpg.Connection) -> None:
    await connection.set_type_codec(
        "jsonb",
        schema="pg_catalog",
        encoder=json.dumps,
        decoder=json.loads,
    )


async def run_review_policy_lifecycle_scenario(url: str) -> None:
    connection, transaction = await begin_test_transaction(url)
    try:
        await seed_market(connection)
        repository = PgArtifactRepository(RepositoryStore(connection))
        service = ReviewPolicyService(repository)
        actor = {
            "id": "reviewer-1",
            "role": "core_admin",
            "github_login": "reviewer",
        }

        first = await service.create_draft(
            version="policy-service-1",
            policy=review_policy_payload("4.26.5"),
            actor=actor,
            request_id="postgres-policy-create-1",
            idempotency_key="postgres-policy-create-1",
        )
        first = await service.activate(
            first["id"],
            actor=actor,
            request_id="postgres-policy-activate-1",
            idempotency_key="postgres-policy-activate-1",
            reason="Activate first PostgreSQL policy",
        )
        second = await service.create_draft(
            version="policy-service-2",
            policy=review_policy_payload("4.27.0"),
            actor=actor,
            request_id="postgres-policy-create-2",
            idempotency_key="postgres-policy-create-2",
        )
        second = await service.activate(
            second["id"],
            actor=actor,
            request_id="postgres-policy-activate-2",
            idempotency_key="postgres-policy-activate-2",
            reason="Replace first PostgreSQL policy",
        )

        first_retired = await repository.get_review_policy(first["id"])
        assert first_retired and first_retired["status"] == "retired"
        active_policy = await repository.get_active_review_policy()
        assert active_policy is not None
        assert active_policy["id"] == second["id"]

        artifact = await repository.create_artifact(artifact_payload("d"))
        artifact = await repository.snapshot_active_review_policy(artifact["id"])
        assert artifact and artifact["policy_version_id"] == second["id"]
        old_run = await repository.create_review_run(
            {
                "artifact_id": artifact["id"],
                "type": "precheck",
                "status": "succeeded",
                "idempotency_key": "postgres-policy-old-run",
            }
        )
        with pytest.raises(ReviewPolicyServiceError) as retired_migration:
            await service.migrate_artifact_snapshot(
                artifact["id"],
                first["id"],
                actor=actor,
                request_id="postgres-artifact-policy-migrate-retired",
                idempotency_key="postgres-artifact-policy-migrate-retired",
                reason="Verify retired policy cannot be a migration target",
            )
        assert retired_migration.value.code == ArtifactErrorCode.REVIEW_POLICY_INVALID.value

        rolled_back = await service.rollback(
            first["id"],
            actor=actor,
            request_id="postgres-policy-rollback-1",
            idempotency_key="postgres-policy-rollback-1",
            reason="Rollback PostgreSQL policy",
        )
        assert rolled_back["status"] == "active"
        retired_second = await repository.get_review_policy(second["id"])
        assert retired_second is not None
        assert retired_second["status"] == "retired"
        active_count = await connection.fetchval(
            "SELECT count(*) FROM review_policies WHERE status = 'active' AND is_default"
        )
        assert active_count == 1

        migrated = await service.migrate_artifact_snapshot(
            artifact["id"],
            first["id"],
            actor=actor,
            request_id="postgres-artifact-policy-migrate",
            idempotency_key="postgres-artifact-policy-migrate",
            reason="Verify PostgreSQL artifact policy migration",
        )
        new_run = await repository.create_review_run(
            {
                "artifact_id": artifact["id"],
                "type": "static",
                "status": "running",
                "idempotency_key": "postgres-policy-new-run",
            }
        )
        assert old_run["policy_version_id"] == second["id"]
        assert migrated["policy_version_id"] == first["id"]
        assert new_run["policy_version_id"] == first["id"]
        migration_decision = next(
            decision
            for decision in await repository.list_review_decisions(artifact["id"])
            if decision["action"] == "policy_migrate"
        )
        assert migration_decision["policy_version_id"] == first["id"]
        policy_migration = migration_decision["metadata"]["policy_migration"]
        assert policy_migration["from_policy_version_id"] == second["id"]
        assert policy_migration["from_policy_sha256"] == second["policy_sha256"]
        assert policy_migration["to_policy_version_id"] == first["id"]
        assert policy_migration["to_policy_sha256"] == first["policy_sha256"]
        assert policy_migration["invalidates_automated_review"] is True

        events = await repository.list_review_policy_events(first["id"])
        assert {event["action"] for event in events} >= {
            "create",
            "validate",
            "activate",
            "retire",
            "rollback",
        }
        assert all(event["diff"].get("redacted") is True for event in events)
    finally:
        await transaction.rollback()
        await connection.close()


async def run_advanced_repository_scenario(url: str) -> None:
    connection, transaction = await begin_test_transaction(url)
    try:
        await seed_market(connection)
        repository = PgArtifactRepository(RepositoryStore(connection))
        policy = await repository.create_review_policy(
            {
                "version": "policy-draft-1",
                "schema_version": "1",
                "policy": {"required_stages": ["precheck", "static", "runtime"]},
                "policy_sha256": "1" * 64,
                "created_by_user_id": "reviewer-1",
                "created_by_nickname": "Reviewer",
            }
        )
        activated_at = datetime.now(UTC).isoformat()
        active = await repository.create_review_policy(
            {
                "version": "policy-active-1",
                "schema_version": "1",
                "status": "active",
                "activated_at": activated_at,
                "policy": {"required_stages": ["precheck", "static"]},
                "policy_sha256": "2" * 64,
            }
        )
        assert active["status"] == "active"
        with pytest.raises(asyncpg.UniqueViolationError):
            async with connection.transaction():
                await repository.create_review_policy(
                    {
                        "version": "policy-active-2",
                        "schema_version": "1",
                        "status": "active",
                        "activated_at": activated_at,
                        "policy": {"required_stages": ["precheck"]},
                        "policy_sha256": "3" * 64,
                    }
                )

        first = await repository.create_artifact(artifact_payload("a"))
        second_payload = artifact_payload("b")
        second_payload["base_artifact_id"] = first["id"]
        second_payload["supersedes_artifact_id"] = first["id"]
        second = await repository.create_artifact(second_payload)
        await repository.bind_artifact_policy(first["id"], policy["id"])
        await repository.replace_artifact_files(
            first["id"],
            [
                {
                    "id": "file-main",
                    "path": "main.py",
                    "sha256": "4" * 64,
                    "size_bytes": 16,
                    "line_count": 2,
                    "is_text": True,
                    "is_entrypoint": True,
                }
            ],
            "5" * 64,
        )
        await repository.replace_artifact_files(
            second["id"],
            [
                {
                    "id": "file-main-next",
                    "path": "main.py",
                    "sha256": "b" * 64,
                    "size_bytes": 18,
                    "line_count": 3,
                    "is_text": True,
                    "is_entrypoint": True,
                }
            ],
            "c" * 64,
        )
        await repository.replace_artifact_diffs(
            second["id"],
            first["id"],
            current_tree_sha256="c" * 64,
            base_tree_sha256="5" * 64,
            diffs=[
                {
                    "base_file_id": "file-main",
                    "current_file_id": "file-main-next",
                    "path": "main.py",
                    "base_path": "main.py",
                    "change_type": "modified",
                    "base_sha256": "4" * 64,
                    "current_sha256": "b" * 64,
                }
            ],
        )
        run = await repository.create_review_run(
            {
                "artifact_id": first["id"],
                "type": "runtime",
                "status": "queued",
                "policy_version_id": policy["id"],
                "tool_name": "runtime-runner",
                "tool_version": "1",
                "input_sha256": "6" * 64,
                "idempotency_key": "runtime-run-once",
            }
        )
        repeated_run = await repository.create_review_run(
            {
                "artifact_id": first["id"],
                "type": "runtime",
                "status": "queued",
                "policy_version_id": policy["id"],
                "idempotency_key": "runtime-run-once",
            }
        )
        assert repeated_run["id"] == run["id"]
        with pytest.raises(ValueError, match=ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value):
            await repository.create_review_run(
                {
                    "artifact_id": second["id"],
                    "type": "runtime",
                    "status": "queued",
                    "idempotency_key": "runtime-run-once",
                }
            )

        archive_run = await repository.create_review_run(
            {
                "artifact_id": first["id"],
                "type": "archive_verify",
                "status": "running",
                "policy_version_id": policy["id"],
                "tool_name": "archive_verify",
                "tool_version": "archive-verify-1.0.0",
                "input_sha256": "d" * 64,
                "idempotency_key": "postgres-archive-verify-run",
            }
        )
        archive_run = await repository.complete_review_run(
            archive_run["id"],
            {
                "status": "succeeded",
                "summary": "Archive verify completed",
                "ruleset_version": "1.0.0",
                "coverage": {
                    "outcome": "completed",
                    "stage_name": "archive_verify",
                    "scope": "full",
                },
            },
        )
        assert archive_run and archive_run["ruleset_version"] == "1.0.0"
        assert archive_run["coverage"]["scope"] == "full"

        dispatch_payload = {
            "artifact_id": first["id"],
            "run_id": run["id"],
            "request": {"schema_version": "1", "artifact_sha256": "a" * 64},
            "request_sha256": "7" * 64,
        }
        dispatch = await repository.create_runtime_dispatch(dispatch_payload)
        repeated_dispatch = await repository.create_runtime_dispatch(dispatch_payload)
        assert repeated_dispatch["id"] == dispatch["id"]
        with pytest.raises(
            ValueError,
            match=ArtifactErrorCode.RUNTIME_DISPATCH_CONFLICT.value,
        ):
            await repository.create_runtime_dispatch(
                {**dispatch_payload, "request_sha256": "0" * 64}
            )
        claimed = await repository.claim_runtime_dispatches("runner-a", 1, 60)
        assert claimed[0]["attempts"] == 1
        assert await repository.renew_runtime_dispatch_lease(dispatch["id"], "runner-a", 60)
        assert await repository.claim_runtime_dispatches("runner-b", 1, 60) == []
        await connection.execute(
            """
            UPDATE runtime_dispatches
               SET lease_expires_at = now() - interval '1 second'
             WHERE id = $1
            """,
            dispatch["id"],
        )
        reclaimed = await repository.claim_runtime_dispatches("runner-b", 1, 60)
        assert reclaimed[0]["attempts"] == 2
        completed = await repository.complete_runtime_dispatch(
            dispatch["id"],
            "runner-b",
            {
                "status": "succeeded",
                "result_key": "private/runtime-result.json",
                "result_sha256": "8" * 64,
                "image_digest": f"sha256:{'9' * 64}",
            },
        )
        assert completed and completed["status"] == "succeeded"
        assert await repository.collect_runtime_dispatch(
            dispatch["id"],
            {
                "status": "succeeded",
                "summary": "runtime passed",
                "raw_result": {"dispatch_id": dispatch["id"]},
                "raw_result_key": "private/runtime-result.json",
                "output_sha256": "8" * 64,
                "coverage": {"outcome": "completed", "stage_name": "runtime"},
                "container_image_digest": f"sha256:{'9' * 64}",
                "worker_id": "runner-b",
            },
            [
                {
                    "fingerprint": "a" * 64,
                    "rule_id": "plugin_initialize_failed",
                    "severity": "high",
                    "category": "plugin_lifecycle",
                    "message": "initialize failed",
                    "source": "runtime",
                    "deterministic": True,
                    "metadata": {"target": "4.26.5"},
                }
            ],
            {
                "artifact_id": first["id"],
                "run_id": run["id"],
                "format": "cyclonedx-json",
                "document_sha256": "c" * 64,
                "object_key": "private/runtime-sbom-collect.json",
                "package_count": 2,
                "generator": "astrbot-runtime-install",
                "tool_version": "cyclonedx-canonical-v1",
            },
        )
        assert await repository.collect_runtime_dispatch(dispatch["id"]) is None
        runtime_runs = await repository.list_review_runs(first["id"])
        collected_run = next(item for item in runtime_runs if item["id"] == run["id"])
        assert collected_run["status"] == "succeeded"
        assert collected_run["coverage"]["outcome"] == "completed"
        runtime_findings = await repository.list_findings(first["id"])
        assert any(item["rule_id"] == "plugin_initialize_failed" for item in runtime_findings)
        runtime_sboms = await repository.list_artifact_sboms(first["id"])
        assert any(item["run_id"] == run["id"] for item in runtime_sboms)
        with pytest.raises(ValueError, match=ArtifactErrorCode.RUNTIME_RESULT_INVALID.value):
            await repository.create_artifact_sbom(
                {
                    "artifact_id": first["id"],
                    "run_id": run["id"],
                    "format": "cyclonedx-json",
                    "document_sha256": "c" * 64,
                    "object_key": "private/different-runtime-sbom.json",
                    "package_count": 2,
                    "generator": "astrbot-runtime-install",
                }
            )

        timeout_run = await repository.create_review_run(
            {
                "artifact_id": first["id"],
                "type": "runtime",
                "status": "queued",
                "idempotency_key": "runtime-timeout-run",
            }
        )
        timeout_dispatch = await repository.create_runtime_dispatch(
            {
                "artifact_id": first["id"],
                "run_id": timeout_run["id"],
                "request": {"schema_version": "1", "artifact_sha256": "a" * 64},
                "request_sha256": "6" * 64,
                "max_attempts": 1,
            }
        )
        assert await repository.claim_runtime_dispatches("runner-timeout", 1, 60)
        await connection.execute(
            """
            UPDATE runtime_dispatches
               SET lease_expires_at = now() - interval '1 second'
             WHERE id = $1
            """,
            timeout_dispatch["id"],
        )
        expired = await repository.expire_runtime_dispatches(10)
        assert [item["id"] for item in expired] == [timeout_dispatch["id"]]
        assert expired[0]["status"] == "timed_out"
        assert await repository.collect_runtime_dispatch(
            timeout_dispatch["id"],
            {
                "status": "timed_out",
                "summary": "runtime timed out",
                "error_code": "runtime_dispatch_timeout",
                "coverage": {"outcome": "failed", "stage_name": "runtime"},
            },
        )

        terminal_run = await repository.create_review_run(
            {
                "artifact_id": first["id"],
                "type": "runtime",
                "status": "running",
                "policy_version_id": policy["id"],
                "idempotency_key": "runtime-terminal-collect-guard",
            }
        )
        terminal_dispatch = await repository.create_runtime_dispatch(
            {
                "artifact_id": first["id"],
                "run_id": terminal_run["id"],
                "request": {"schema_version": "1", "artifact_sha256": "a" * 64},
                "request_sha256": "5" * 64,
            }
        )
        assert await repository.cancel_runtime_dispatch(
            terminal_dispatch["id"],
            error_code="runtime_cancelled",
            error_message="runtime was cancelled",
        )
        assert await repository.complete_review_run(
            terminal_run["id"],
            {
                "status": "failed",
                "summary": "runtime already failed",
                "error_code": "runtime_cancelled",
                "coverage": {"outcome": "failed", "stage_name": "runtime"},
            },
        )
        with pytest.raises(ValueError, match=ArtifactErrorCode.RUNTIME_RESULT_INVALID.value):
            await repository.collect_runtime_dispatch(
                terminal_dispatch["id"],
                {
                    "status": "failed",
                    "summary": "must not overwrite a terminal run",
                    "error_code": "runtime_cancelled",
                    "coverage": {"outcome": "failed", "stage_name": "runtime"},
                },
            )
        guarded_dispatch = await repository.get_runtime_dispatch(terminal_dispatch["id"])
        assert guarded_dispatch and guarded_dispatch["collected_at"] is None

        targeted_run = await repository.create_review_run(
            {
                "artifact_id": first["id"],
                "type": "runtime",
                "status": "running",
                "policy_version_id": policy["id"],
                "idempotency_key": "runtime-targeted-failure",
            }
        )
        sibling_run = await repository.create_review_run(
            {
                "artifact_id": first["id"],
                "type": "runtime",
                "status": "running",
                "policy_version_id": policy["id"],
                "idempotency_key": "runtime-sibling-stays-open",
            }
        )
        assert (
            await repository.fail_open_review_runs(
                first["id"],
                "runtime",
                error_code="runtime_collect_failed",
                summary="one target failed",
                run_id=targeted_run["id"],
            )
            == 1
        )
        targeted_runs = await repository.list_review_runs(first["id"])
        assert (
            next(item for item in targeted_runs if item["id"] == targeted_run["id"])["status"]
            == "failed"
        )
        assert (
            next(item for item in targeted_runs if item["id"] == sibling_run["id"])["status"]
            == "running"
        )

        thread = await repository.create_review_comment(
            {
                "artifact_id": first["id"],
                "file_id": "file-main",
                "file_path": "main.py",
                "file_sha256": "4" * 64,
                "side": "current",
                "line_start": 1,
                "line_end": 1,
                "body": "Review this line",
                "reviewer_user_id": "reviewer-1",
                "reviewer_nickname": "Reviewer",
                "reviewer_role": "admin",
                "idempotency_key": "comment-once",
            }
        )
        repeated_thread = await repository.create_review_comment(
            {
                "artifact_id": first["id"],
                "file_id": "file-main",
                "file_path": "main.py",
                "file_sha256": "4" * 64,
                "side": "current",
                "line_start": 1,
                "line_end": 1,
                "body": "Review this line",
                "reviewer_user_id": "reviewer-1",
                "reviewer_nickname": "Reviewer",
                "reviewer_role": "admin",
                "idempotency_key": "comment-once",
            }
        )
        assert repeated_thread["id"] == thread["id"]
        with pytest.raises(ValueError, match=ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value):
            await repository.create_review_comment(
                {
                    "artifact_id": first["id"],
                    "file_id": "file-main",
                    "file_path": "main.py",
                    "file_sha256": "4" * 64,
                    "side": "current",
                    "line_start": 1,
                    "line_end": 1,
                    "body": "Different body",
                    "reviewer_user_id": "reviewer-1",
                    "reviewer_nickname": "Reviewer",
                    "reviewer_role": "admin",
                    "idempotency_key": "comment-once",
                }
            )
        replied = await repository.append_review_comment_event(
            thread["id"],
            {
                "type": "reply",
                "body": "Addressed",
                "actor_user_id": "owner-1",
                "actor_nickname": "Alice",
                "actor_role": "author",
                "expected_version": 1,
                "idempotency_key": "comment-reply-once",
            },
        )
        assert replied and replied["version"] == 2
        replayed_reply = await repository.append_review_comment_event(
            thread["id"],
            {
                "type": "reply",
                "body": "Addressed",
                "actor_user_id": "owner-1",
                "actor_nickname": "Alice",
                "actor_role": "author",
                "expected_version": 1,
                "idempotency_key": "comment-reply-once",
            },
        )
        assert replayed_reply and replayed_reply["version"] == 2
        with pytest.raises(ValueError, match=ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value):
            await repository.append_review_comment_event(
                thread["id"],
                {
                    "type": "reply",
                    "body": "Different replay body",
                    "actor_user_id": "owner-1",
                    "actor_nickname": "Alice",
                    "actor_role": "author",
                    "expected_version": 1,
                    "idempotency_key": "comment-reply-once",
                },
            )
        with pytest.raises(ValueError, match=ArtifactErrorCode.COMMENT_VERSION_CONFLICT.value):
            await repository.append_review_comment_event(
                thread["id"],
                {
                    "type": "resolve",
                    "actor_user_id": "reviewer-1",
                    "actor_nickname": "Reviewer",
                    "actor_role": "admin",
                    "expected_version": 1,
                    "idempotency_key": "comment-stale-version",
                },
            )
        edited = await repository.append_review_comment_event(
            thread["id"],
            {
                "type": "edit",
                "body": "Updated review line",
                "actor_user_id": "reviewer-1",
                "actor_nickname": "Reviewer",
                "actor_role": "admin",
                "expected_version": 2,
                "idempotency_key": "comment-edit-once",
            },
        )
        assert edited and edited["body"] == "Updated review line"
        resolved = await repository.append_review_comment_event(
            thread["id"],
            {
                "type": "resolve",
                "actor_user_id": "reviewer-1",
                "actor_nickname": "Reviewer",
                "actor_role": "admin",
                "expected_version": 3,
                "idempotency_key": "comment-resolve-once",
            },
        )
        assert resolved and resolved["resolved"] is True
        reopened = await repository.append_review_comment_event(
            thread["id"],
            {
                "type": "reopen",
                "actor_user_id": "reviewer-1",
                "actor_nickname": "Reviewer",
                "actor_role": "admin",
                "expected_version": 4,
                "idempotency_key": "comment-reopen-once",
            },
        )
        assert reopened and reopened["resolved"] is False
        addressed = await repository.append_review_comment_event(
            thread["id"],
            {
                "type": "author_addressed",
                "actor_user_id": "owner-1",
                "actor_nickname": "Alice",
                "actor_role": "author",
                "expected_version": 5,
                "idempotency_key": "comment-addressed-once",
            },
        )
        assert addressed and addressed["version"] == 6 and addressed["resolved"] is False
        assert await repository.count_review_comments(first["id"]) == 1
        stored_thread = await repository.get_review_comment(first["id"], thread["id"])
        assert stored_thread and len(stored_thread["events"]) == 6
        assert await repository.list_review_comments(first["id"], limit=1, offset=0)

        findings = await repository.replace_findings(
            first["id"],
            run["id"],
            [
                {
                    "fingerprint": "runtime-import-failure",
                    "severity": "high",
                    "message": "import failed",
                    "source": "runtime",
                    "deterministic": True,
                }
            ],
        )
        finding = findings[0]
        await repository.update_finding_state(
            finding["id"],
            {
                "expected_version": 1,
                "status": "accepted",
                "correlation": {"same_sha": True},
                "actor_user_id": "reviewer-1",
                "actor_nickname": "Reviewer",
                "actor_source": "user",
                "idempotency_key": "finding-state-once",
            },
        )
        replaced_findings = await repository.replace_findings(
            first["id"],
            run["id"],
            [
                {
                    "fingerprint": "runtime-import-failure",
                    "severity": "critical",
                    "message": "import still fails",
                    "source": "runtime",
                    "deterministic": True,
                }
            ],
        )
        assert replaced_findings[0]["id"] == finding["id"]
        assert replaced_findings[0]["status"] == "accepted"
        assert replaced_findings[0]["correlation"] == {"same_sha": True}
        assert len(await repository.list_finding_events(first["id"])) == 1

        await repository.transition_review_status(first["id"], "prechecking")
        await repository.transition_review_status(first["id"], "scanning")
        await repository.transition_review_status(first["id"], "pending_review")
        decided = await repository.decide_artifact(
            first["id"],
            action="request_changes",
            target_status="changes_requested",
            reason="Changes required",
            reviewer={"id": "reviewer-1", "internal_username": "reviewer"},
            idempotency_key="decision-once",
            policy_version_id=policy["id"],
        )
        repeated_decision = await repository.decide_artifact(
            first["id"],
            action="request_changes",
            target_status="changes_requested",
            reason="Changes required",
            reviewer={"id": "reviewer-1", "internal_username": "reviewer"},
            idempotency_key="decision-once",
            policy_version_id=policy["id"],
        )
        assert decided and repeated_decision
        assert decided["review_status"] == "changes_requested"
        with pytest.raises(ValueError, match=ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value):
            await repository.decide_artifact(
                second["id"],
                action="reject",
                target_status="rejected",
                reason="Unsafe",
                reviewer={"id": "reviewer-1", "internal_username": "reviewer"},
                idempotency_key="decision-once",
            )

        sbom = await repository.create_artifact_sbom(
            {
                "artifact_id": first["id"],
                "run_id": run["id"],
                "format": "cyclonedx-json",
                "document_sha256": "9" * 64,
                "object_key": "private/sbom.json",
                "package_count": 2,
                "generator": "runtime-runner",
            }
        )
        assert sbom["package_count"] == 2

        with pytest.raises((asyncpg.RestrictViolationError, asyncpg.ForeignKeyViolationError)):
            async with connection.transaction():
                await connection.execute(
                    "DELETE FROM review_policies WHERE id = $1",
                    policy["id"],
                )

        await connection.execute("DELETE FROM market_users WHERE id = 'reviewer-1'")
        policy_after_user_delete = await repository.get_review_policy(policy["id"])
        assert policy_after_user_delete
        assert policy_after_user_delete["created_by_user_id"] is None
        comment_after_user_delete = await repository.get_review_comment(first["id"], thread["id"])
        assert comment_after_user_delete
        assert comment_after_user_delete["reviewer_user_id"] is None
        assert comment_after_user_delete["reviewer_nickname"] == "Reviewer"
        reviewer_events = [
            event
            for event in comment_after_user_delete["events"]
            if event["actor_nickname"] == "Reviewer"
        ]
        assert reviewer_events and all(event["actor_user_id"] is None for event in reviewer_events)

        await connection.execute("DELETE FROM plugin_artifacts WHERE id = $1", first["id"])
        second_after_delete = await repository.get_artifact(second["id"])
        assert second_after_delete
        assert second_after_delete["base_artifact_id"] is None
        assert second_after_delete["supersedes_artifact_id"] is None
        diffs_after_delete = await repository.list_artifact_diffs(second["id"])
        assert diffs_after_delete[0]["base_artifact_id"] is None
        assert diffs_after_delete[0]["base_file_id"] is None
        assert diffs_after_delete[0]["base_sha256"] == "4" * 64
        assert await repository.get_runtime_dispatch(dispatch["id"]) is None
        assert await repository.list_artifact_sboms(first["id"]) == []
    finally:
        await transaction.rollback()
        await connection.close()


async def run_diff_service_scenario(url: str, root: Path) -> None:
    connection, transaction = await begin_test_transaction(url)
    try:
        await seed_market(connection)
        repository = PgArtifactRepository(RepositoryStore(connection))
        storage = LocalArtifactStorage(root, "https://cdn.example.test")
        base = await repository.create_artifact(artifact_payload("4"))
        current_payload = artifact_payload("5")
        current_payload["base_artifact_id"] = base["id"]
        current = await repository.create_artifact(current_payload)

        base_content = b"value = 1\n"
        current_content = b"value = 2\n"
        base_file_id = "file-pg-base-main"
        current_file_id = "file-pg-current-main"
        base_key = build_content_key(base["id"], base_file_id)
        current_key = build_content_key(current["id"], current_file_id)
        await storage.put_text_content(base_key, base_content)
        await storage.put_text_content(current_key, current_content)
        base_manifest = [
            {
                "id": base_file_id,
                "path": "main.py",
                "language": "python",
                "mime_type": "text/x-python",
                "sha256": hashlib.sha256(base_content).hexdigest(),
                "size_bytes": len(base_content),
                "line_count": 1,
                "is_text": True,
                "content_key": base_key,
                "is_entrypoint": True,
            }
        ]
        current_manifest = [
            {
                "id": current_file_id,
                "path": "main.py",
                "language": "python",
                "mime_type": "text/x-python",
                "sha256": hashlib.sha256(current_content).hexdigest(),
                "size_bytes": len(current_content),
                "line_count": 1,
                "is_text": True,
                "content_key": current_key,
                "is_entrypoint": True,
            }
        ]
        base_tree = manifest_tree_sha256(base_manifest)
        current_tree = manifest_tree_sha256(current_manifest)
        await repository.replace_artifact_files(base["id"], base_manifest, base_tree)
        await repository.replace_artifact_files(current["id"], current_manifest, current_tree)
        current = await repository.get_artifact(current["id"])
        assert current is not None

        service = ArtifactDiffService()
        first = await service.build(
            artifact=current,
            repository=repository,
            storage=storage,
        )
        second = await service.build(
            artifact=current,
            repository=repository,
            storage=storage,
        )
        diffs = await repository.list_artifact_diffs(current["id"])
        assert first.input_sha256 == second.input_sha256
        assert first.output_sha256 == second.output_sha256
        assert len(diffs) == 1
        assert diffs[0]["base_tree_sha256"] == base_tree
        assert diffs[0]["current_tree_sha256"] == current_tree
        assert diffs[0]["hunks_key"]
        assert await repository.get_artifact_file(current["id"], current_file_id) is not None
        assert await repository.get_artifact_file(current["id"], base_file_id) is None
        assert await repository.get_artifact_diff(current["id"], diffs[0]["id"]) is not None
        assert await repository.get_artifact_diff(base["id"], diffs[0]["id"]) is None
        content_service = ArtifactContentService(repository, storage)
        file_page = await content_service.list_files(current, limit=20, offset=0)
        file_content = await content_service.read_file(
            current,
            current_file_id,
            start_line=1,
            line_limit=20,
        )
        diff_page = await content_service.list_diffs(current, limit=20, offset=0)
        diff_content = await content_service.read_diff(current, diffs[0]["id"])
        assert file_page["items"][0]["id"] == current_file_id
        assert file_content["lines"] == [{"number": 1, "text": "value = 2"}]
        assert diff_page["items"][0]["id"] == diffs[0]["id"]
        assert diff_content["hunks_available"] is True
        assert diff_content["hunks"]

        await connection.execute(
            "UPDATE plugin_artifacts SET tree_sha256 = $2 WHERE id = $1",
            current["id"],
            "0" * 64,
        )
        with pytest.raises(DiffBuildError) as caught:
            await service.build(
                artifact=current,
                repository=repository,
                storage=storage,
            )
        assert caught.value.code == ArtifactErrorCode.DIFF_TREE_CHANGED.value
        assert caught.value.retryable is True
    finally:
        await transaction.rollback()
        await connection.close()


async def run_artifact_graph_and_external_review_scenario(url: str) -> None:
    connection, transaction = await begin_test_transaction(url)
    try:
        await seed_market(connection)
        repository = PgArtifactRepository(RepositoryStore(connection))
        service = ReviewPolicyService(repository)
        actor = {
            "id": "reviewer-1",
            "role": "core_admin",
            "github_login": "reviewer",
        }
        policy_doc = review_policy_payload("4.26.5")
        policy_doc["required_stages"] = ["static", "diff", "import_graph"]
        policy_doc["runtime_targets"] = []
        policy_doc["dependency"]["enabled"] = False
        draft = await service.create_draft(
            version="pg-graph-external-v1",
            policy=policy_doc,
            actor=actor,
            request_id="pg-graph-external-create",
            idempotency_key="pg-graph-external-create",
        )
        policy = await service.activate(
            draft["id"],
            actor=actor,
            request_id="pg-graph-external-activate",
            idempotency_key="pg-graph-external-activate",
            reason="Activate graph and external review policy",
        )
        artifact = await repository.create_artifact(
            {**artifact_payload("6"), "policy_version_id": policy["id"]}
        )
        helper_sha = hashlib.sha256(b"VALUE = 1\n").hexdigest()
        main_sha = hashlib.sha256(b"from . import helper\n").hexdigest()
        manifests = [
            {
                "id": "file-pg-graph-helper",
                "path": "helper.py",
                "language": "python",
                "mime_type": "text/x-python",
                "sha256": helper_sha,
                "size_bytes": 10,
                "line_count": 1,
                "is_text": True,
                "content_key": build_content_key(artifact["id"], "file-pg-graph-helper"),
            },
            {
                "id": "file-pg-graph-main",
                "path": "main.py",
                "language": "python",
                "mime_type": "text/x-python",
                "sha256": main_sha,
                "size_bytes": 21,
                "line_count": 1,
                "is_text": True,
                "content_key": build_content_key(artifact["id"], "file-pg-graph-main"),
            },
        ]
        tree_sha256 = manifest_tree_sha256(manifests)
        await repository.replace_artifact_files(artifact["id"], manifests, tree_sha256)
        files = await repository.list_artifact_files(artifact["id"])
        files_by_path = {item["path"]: item for item in files}
        updated_files, edges = await repository.replace_artifact_graph(
            artifact["id"],
            tree_sha256=tree_sha256,
            files=[
                {
                    "file_id": files_by_path["helper.py"]["id"],
                    "is_entrypoint": False,
                    "is_reachable": True,
                    "graph_status": "complete",
                    "scan_summary": {},
                },
                {
                    "file_id": files_by_path["main.py"]["id"],
                    "is_entrypoint": True,
                    "is_reachable": True,
                    "graph_status": "complete",
                    "scan_summary": {},
                },
            ],
            edges=[
                {
                    "source_file_id": files_by_path["main.py"]["id"],
                    "target_file_id": files_by_path["helper.py"]["id"],
                    "target_name": "helper",
                    "edge_type": "from",
                    "line_start": 1,
                    "metadata": {"symbol": "helper"},
                }
            ],
            coverage={"complete": True, "stage_name": "import_graph"},
        )
        assert len(edges) == 1
        assert edges[0]["source_file_id"] == files_by_path["main.py"]["id"]
        assert edges[0]["target_file_id"] == files_by_path["helper.py"]["id"]
        assert edges[0]["target_name"] == "helper"
        assert all(item["graph_status"] == "complete" for item in updated_files)

        unrelated_base = await repository.create_artifact(artifact_payload("7"))
        with pytest.raises(ValueError, match=ArtifactErrorCode.DIFF_BASE_INVALID.value):
            await repository.replace_artifact_graph(
                artifact["id"],
                tree_sha256=tree_sha256,
                files=[
                    {
                        "file_id": item["id"],
                        "is_entrypoint": item["is_entrypoint"],
                        "is_reachable": item["is_reachable"],
                        "graph_status": item["graph_status"],
                        "scan_summary": item["scan_summary"],
                    }
                    for item in files
                ],
                edges=[],
                coverage={"complete": False},
                base_artifact_id=unrelated_base["id"],
                base_tree_sha256=str(unrelated_base["tree_sha256"]),
            )

        with pytest.raises(ValueError, match=ArtifactErrorCode.DIFF_BASE_INVALID.value):
            await repository.replace_artifact_graph(
                artifact["id"],
                tree_sha256=tree_sha256,
                files=[
                    {
                        "file_id": item["id"],
                        "is_entrypoint": item["is_entrypoint"],
                        "is_reachable": item["is_reachable"],
                        "graph_status": item["graph_status"],
                        "scan_summary": item["scan_summary"],
                    }
                    for item in files
                ],
                edges=[],
                coverage={"complete": False},
                base_artifact_id="artifact-missing",
                base_tree_sha256="1" * 64,
            )
        assert len(await repository.list_dependency_edges(artifact["id"])) == 1

        with pytest.raises(ValueError, match=ArtifactErrorCode.DIFF_TREE_CHANGED.value):
            await repository.replace_artifact_graph(
                artifact["id"],
                tree_sha256="0" * 64,
                files=[],
                edges=[],
                coverage={"complete": False},
            )

        # Register external review dispatch atomically, verify due listing, and close timeout.
        await connection.execute(
            "UPDATE plugin_artifacts SET review_status='scanning' WHERE id=$1",
            artifact["id"],
        )
        now = datetime.now(UTC)
        registered = await repository.register_external_review_dispatch(
            artifact_id=artifact["id"],
            request_payload={
                "request_id": "xrv_pg_graph_1",
                "artifact_id": artifact["id"],
                "attempt": 1,
                "reviewer_id": "reviewer-lab-1",
                "policy_version_id": policy["id"],
                "source_snapshot": {"archive_sha256": artifact["archive_sha256"]},
                "target_snapshot": {},
                "request_body": b"{}",
                "request_sha256": "d" * 64,
                "queued_at": now - timedelta(minutes=1),
                "queue_deadline_at": now - timedelta(seconds=5),
                "deadline_at": now + timedelta(minutes=10),
            },
            job_payload={"request_id": "xrv_pg_graph_1", "attempt": 1},
            idempotency_key="external-dispatch:xrv_pg_graph_1",
        )
        assert registered["request"]["request_id"] == "xrv_pg_graph_1"
        assert registered["job"]["type"] == "external_review_dispatch"
        due = await repository.list_due_external_review_requests(now=now, limit=10)
        assert any(item["request_id"] == "xrv_pg_graph_1" for item in due)
        closed = await repository.close_external_review_timeout(
            request_id="xrv_pg_graph_1",
            phase="queue_timeout",
            terminal_status="queue_timeout",
            terminal_reason="external_review_queue_timeout",
            now=now,
        )
        assert closed is not None
        assert closed["request"]["request_state"] == "terminal"
        assert closed["request"]["terminal_status"] == "queue_timeout"
        assert closed["route_job_id"]
        jobs = await repository.list_artifact_jobs(artifact["id"])
        assert any(item["type"] == "route_review" for item in jobs)
    finally:
        await transaction.rollback()
        await connection.close()


@asynccontextmanager
async def pg_connection(url: str) -> AsyncIterator[asyncpg.Connection]:
    connection = await asyncpg.connect(url)
    try:
        yield connection
    finally:
        await connection.close()


async def begin_test_transaction(url: str) -> tuple[asyncpg.Connection, Transaction]:
    connection = await asyncpg.connect(url)
    try:
        await _configure_json_codec(connection)
        transaction = connection.transaction()
        await transaction.start()
        return connection, transaction
    except BaseException:
        await connection.close()
        raise


async def seed_market(connection: asyncpg.Connection) -> None:
    await connection.execute(
        """
        INSERT INTO market_users (
            id, github_id, github_login, github_name, role
        )
        VALUES
            ('owner-1', '100', 'alice', 'Alice', 'user'),
            ('reviewer-1', '200', 'reviewer', 'Reviewer', 'admin')
        """
    )
    await connection.execute(
        """
        INSERT INTO market_plugins (
            id, name, display_name, desc_text, author, repo,
            owner_user_id, owner_github_login, status
        )
        VALUES (
            'plugin-1', 'astrbot_plugin_advanced', 'Advanced',
            'Advanced review fixture', 'Alice',
            'https://github.com/alice/astrbot_plugin_advanced',
            'owner-1', 'alice', 'pending'
        )
        """
    )


def artifact_payload(digest: str) -> dict[str, Any]:
    return {
        "plugin_id": "plugin-1",
        "version": "v1.0.0",
        "normalized_version": "1.0.0",
        "source_type": "upload",
        "source_repo": "https://github.com/alice/astrbot_plugin_advanced",
        "archive_sha256": digest * 64,
        "size_bytes": 128,
        "quarantine_key": f"artifacts/{digest * 8}/source.zip",
        "submitted_by": "owner-1",
        "submitted_by_snapshot": {"github_login": "alice"},
    }


def review_policy_payload(astrbot_version: str) -> dict[str, Any]:
    return {
        "schema_version": "1",
        "required_stages": ["static", "runtime", "dependency"],
        "runtime_targets": [{"astrbot": astrbot_version, "python": "3.12"}],
        "limits": {
            "cpu": 1,
            "memory_mb": 768,
            "pids": 128,
            "timeout_seconds": 120,
        },
        "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
        "llm": {"enabled": False},
        "malware": {"clamav": False},
        "dependency": {"enabled": True, "max_severity": "high"},
        "routing": {"auto_approve": False, "manual_review_at": "low"},
    }


def test_postgres_enforces_current_market_plugin_categories() -> None:
    asyncio.run(run_category_constraint_scenario())


async def run_category_constraint_scenario() -> None:
    async with isolated_database() as url:
        connection = await asyncpg.connect(url)
        try:
            await seed_market(connection)
            await connection.execute(
                "UPDATE market_plugins "
                "SET category = 'utility', suggested_category = 'ai_context', "
                "metadata = jsonb_set(metadata, '{category}', '\"utility\"') "
                "WHERE id = 'plugin-1'"
            )

            row = await connection.fetchrow(
                "SELECT category, suggested_category, metadata->>'category' AS metadata_category "
                "FROM market_plugins WHERE id = 'plugin-1'"
            )
            assert row is not None
            assert (row["category"], row["suggested_category"]) == ("utility", "ai_context")
            assert row["metadata_category"] == "utility"

            with pytest.raises(asyncpg.exceptions.CheckViolationError):
                await connection.execute(
                    "UPDATE market_plugins SET category = 'ai_tools' WHERE id = 'plugin-1'"
                )
        finally:
            await connection.close()


def test_persist_external_evidence_correlation_matches_between_pg_and_memory() -> None:
    asyncio.run(_run_correlation_parity_scenario(database_url()))


async def _run_correlation_parity_scenario(url: str) -> None:
    from types import SimpleNamespace

    from app.artifacts.repository import InMemoryArtifactRepository

    connection, transaction = await begin_test_transaction(url)
    try:
        await seed_market(connection)
        await connection.execute(
            """
            INSERT INTO plugin_artifacts (
                id, plugin_id, source_type, source_repo, archive_sha256,
                size_bytes, quarantine_key, path_suffix
            )
            VALUES (
                'artifact-corr-1', 'plugin-1', 'upload', $1, $2, 128,
                'artifacts/corr-1/source.zip', 'abcdef1234'
            )
            """,
            "https://github.com/alice/astrbot_plugin_advanced",
            "a" * 64,
        )
        pg_repo = PgArtifactRepository(RepositoryStore(connection))
        memory_repo = InMemoryArtifactRepository()
        memory_artifact: dict[str, Any] = {"id": "artifact-corr-1", "review_status": "scanning"}
        memory_repo.artifacts["artifact-corr-1"] = memory_artifact
        now_dt = datetime.now(UTC)

        def build_evidence(run_id: str, correlation: dict[str, Any]) -> Any:
            return SimpleNamespace(
                runs=[
                    {
                        "id": run_id,
                        "type": "dependency",
                        "status": "succeeded",
                        "attempt": 1,
                        "summary": "dependency correlation parity",
                        "coverage": {},
                        "raw_result": {},
                        "queued_at": now_dt,
                        "started_at": now_dt,
                        "completed_at": now_dt,
                    }
                ],
                findings=[
                    {
                        "run_id": run_id,
                        "fingerprint": "fp-corr-parity",
                        "rule_id": "GHSA-corr-parity",
                        "file_path": "requirements.txt",
                        "severity": "high",
                        "category": "dependency",
                        "message": "correlation parity",
                        "suggestion": "",
                        "evidence_excerpt": "",
                        "confidence": None,
                        "metadata": {"origin": "plugin"},
                        "source": "dependency",
                        "deterministic": True,
                        "correlation": correlation,
                    }
                ],
                suggested_category="",
                category_confidence=None,
                category_reason="",
            )

        first = build_evidence(
            "run-corr-pg-1",
            {
                "admin_note": "initial",
                "origin_trace": "first-insert",
                "verification": {"round": 1},
                "egress": {"round": 1},
                "dependency": {"origin": "plugin", "round": 1},
            },
        )
        async with connection.transaction():
            await pg_repo._pg_persist_external_evidence(
                connection,
                artifact_id="artifact-corr-1",
                policy_version_id="",
                evidence=first,
                now_dt=now_dt,
            )
        memory_repo._memory_persist_external_evidence(
            artifact=memory_artifact,
            policy_version_id="",
            evidence=build_evidence(
                "run-corr-mem-1",
                {
                    "admin_note": "initial",
                    "origin_trace": "first-insert",
                    "verification": {"round": 1},
                    "egress": {"round": 1},
                    "dependency": {"origin": "plugin", "round": 1},
                },
            ),
            now_dt=now_dt,
        )

        await connection.execute(
            """
            UPDATE review_findings
               SET correlation = correlation
                   || '{"admin_note": "admin-edited", "stable_artifact_id": "art-base"}'::jsonb
             WHERE artifact_id = 'artifact-corr-1' AND fingerprint = 'fp-corr-parity'
            """
        )
        for values in memory_repo.findings.values():
            for item in values:
                if item["fingerprint"] == "fp-corr-parity":
                    item["correlation"]["admin_note"] = "admin-edited"
                    item["correlation"]["stable_artifact_id"] = "art-base"

        second_correlation = {
            "admin_note": "reviewer-must-not-overwrite",
            "incoming_non_evidence_drop": "drop-me",
            "verification": {"round": 2},
            "dependency": {"origin": "plugin", "round": 2},
        }
        async with connection.transaction():
            await pg_repo._pg_persist_external_evidence(
                connection,
                artifact_id="artifact-corr-1",
                policy_version_id="",
                evidence=build_evidence("run-corr-pg-2", second_correlation),
                now_dt=now_dt + timedelta(minutes=1),
            )
        memory_repo._memory_persist_external_evidence(
            artifact=memory_artifact,
            policy_version_id="",
            evidence=build_evidence("run-corr-mem-2", second_correlation),
            now_dt=now_dt + timedelta(minutes=1),
        )

        pg_row = await connection.fetchrow(
            "SELECT correlation FROM review_findings "
            "WHERE artifact_id = 'artifact-corr-1' AND fingerprint = 'fp-corr-parity'"
        )
        assert pg_row is not None
        pg_corr = pg_row["correlation"]
        mem_items = [
            item
            for values in memory_repo.findings.values()
            for item in values
            if item["artifact_id"] == "artifact-corr-1" and item["fingerprint"] == "fp-corr-parity"
        ]
        assert len(mem_items) == 1
        expected = {
            "origin_trace": "first-insert",
            "admin_note": "admin-edited",
            "stable_artifact_id": "art-base",
            "verification": {"round": 2},
            "dependency": {"origin": "plugin", "round": 2},
        }
        assert pg_corr == expected
        assert mem_items[0]["correlation"] == expected
        assert pg_corr == mem_items[0]["correlation"]

        counts = await connection.fetchrow(
            """
            SELECT
              (SELECT count(*) FROM review_findings
                WHERE artifact_id = 'artifact-corr-1' AND fingerprint = 'fp-corr-parity') AS f_count,
              (SELECT count(*) FROM review_runs WHERE artifact_id = 'artifact-corr-1') AS r_count
            """
        )
        assert counts is not None
        assert counts["f_count"] == 1
        assert counts["r_count"] == 2
    finally:
        await transaction.rollback()
        await connection.close()


def test_worker_idle_perf_revision_and_predicates_against_postgres() -> None:
    asyncio.run(run_worker_idle_perf_revision_scenario())


async def run_worker_idle_perf_revision_scenario() -> None:
    async with (
        isolated_database() as url,
        pg_connection(url) as connection,
        connection.transaction(),
    ):
        await _configure_json_codec(connection)
        repository_store = RepositoryStore(connection)
        object_repository = PgObjectStorageRepository(repository_store)
        artifact_repository = PgArtifactRepository(repository_store)
        await object_repository.upsert_profile(
            StorageProfile(
                id="pg-revision-profile",
                name="PG revision fixture",
                backend=StorageBackend.LOCAL,
                status=StorageProfileStatus.RETIRED,
            )
        )
        manager = StorageManager(
            store=repository_store,
            settings=load_settings({"OAUTH_CREDENTIAL_KEY": "pg-revision-test-key"}),
            repository=object_repository,
        )
        manager._initialized = True
        original_list_objects = object_repository.list_objects
        list_calls = 0

        async def counted_list_objects(*args: Any, **kwargs: Any) -> list[StorageObjectRecord]:
            nonlocal list_calls
            list_calls += 1
            return await original_list_objects(*args, **kwargs)

        counted_patch = patch.object(object_repository, "list_objects", new=counted_list_objects)
        counted_patch.start()
        rev_initial = await object_repository.get_objects_revision()
        assert rev_initial == 1
        await manager.refresh()
        await manager.refresh()
        assert list_calls == 1

        record = StorageObjectRecord(
            id="pg-revision-object",
            purpose=StoragePurpose.ARTIFACT_PUBLISHED,
            profile_id="pg-revision-profile",
            backend="local",
            namespace="",
            key="initial.zip",
            size_bytes=1,
            sha256="a" * 64,
            content_type="application/zip",
            status=StorageObjectStatus.ACTIVE,
        )
        await object_repository.upsert_object(record)
        rev_after_insert = await object_repository.get_objects_revision()
        assert rev_after_insert > rev_initial
        await manager.refresh()
        assert list_calls == 2
        assert manager.service.get_object_record(record.id) is not None

        await connection.execute(
            """
            UPDATE market_storage_objects
               SET object_key = 'metadata-update.zip', sha256 = $1, updated_at = updated_at
             WHERE id = $2
            """,
            "b" * 64,
            record.id,
        )
        rev_after_update = await object_repository.get_objects_revision()
        assert rev_after_update > rev_after_insert
        await manager.refresh()
        assert list_calls == 3
        updated = manager.service.get_object_record(record.id)
        assert updated is not None
        assert updated.key == "metadata-update.zip"
        assert updated.sha256 == "b" * 64

        await object_repository.delete_object_record(record.id)
        rev_after_delete = await object_repository.get_objects_revision()
        assert rev_after_delete > rev_after_update
        await connection.execute("DELETE FROM market_storage_objects")
        rev_after_empty_delete = await object_repository.get_objects_revision()
        assert rev_after_empty_delete > rev_after_delete
        await connection.execute("TRUNCATE market_storage_objects CASCADE")
        rev_after_truncate = await object_repository.get_objects_revision()
        assert rev_after_truncate > rev_after_empty_delete
        await object_repository.upsert_object(record)
        rev_after_reinsert = await object_repository.get_objects_revision()
        assert rev_after_reinsert > rev_after_truncate
        await manager.refresh()
        assert list_calls == 4
        assert manager.service.get_object_record(record.id) is not None

        previous_revision = manager._objects_revision
        await connection.execute(
            "UPDATE market_storage_objects SET sha256 = $1, updated_at = updated_at WHERE id = $2",
            "c" * 64,
            record.id,
        )

        async def fail_list_objects(*args: Any, **kwargs: Any) -> list[StorageObjectRecord]:
            raise RuntimeError("object scan failed")

        failing_patch = patch.object(object_repository, "list_objects", new=fail_list_objects)
        failing_patch.start()
        with pytest.raises(RuntimeError, match="object scan failed"):
            await manager.refresh()
        assert manager._objects_revision == previous_revision
        failing_patch.stop()
        await manager.refresh()
        assert list_calls == 5
        refreshed_record = manager.service.get_object_record(record.id)
        assert refreshed_record is not None
        assert refreshed_record.sha256 == "c" * 64

        await connection.executemany(
            """
            INSERT INTO artifact_jobs (id, type, status, idempotency_key, available_at, lease_expires_at)
            VALUES ($1, 'precheck', 'running', $2, now() - interval '1 hour', now() + interval '1 hour')
            """,
            [(f"active-running-job-{idx}", f"active-running-job-{idx}") for idx in range(25)],
        )
        await connection.execute("ANALYZE artifact_jobs")
        await connection.execute("SET LOCAL enable_seqscan = off")
        explain_plans = {
            "revision": await connection.fetch(
                "EXPLAIN (COSTS OFF) SELECT revision FROM market_storage_objects_meta WHERE singleton = TRUE"
            ),
            "runnable": await connection.fetch(
                """
                EXPLAIN (COSTS OFF)
                SELECT (
                    EXISTS (
                        SELECT 1 FROM artifact_jobs
                         WHERE attempts < max_attempts
                           AND status = 'queued'
                           AND available_at <= now()
                    ) OR EXISTS (
                        SELECT 1 FROM artifact_jobs
                         WHERE attempts < max_attempts
                           AND status = 'running'
                           AND lease_expires_at IS NOT NULL
                           AND lease_expires_at <= now()
                    )
                ) AS has_runnable
                """
            ),
            "outbox": await connection.fetch(
                """
                EXPLAIN (COSTS OFF)
                SELECT (
                    EXISTS (
                        SELECT 1 FROM outbox_events
                         WHERE attempts < 5
                           AND status IN ('queued', 'failed')
                           AND available_at <= now()
                    ) OR EXISTS (
                        SELECT 1 FROM outbox_events
                         WHERE attempts < 5
                           AND status = 'running'
                           AND lease_expires_at < now()
                    )
                ) AS has_pending
                """
            ),
            "heartbeat_prune": await connection.fetch(
                "EXPLAIN (COSTS OFF) DELETE FROM review_worker_heartbeats WHERE expires_at < now()"
            ),
            "progress_prune": await connection.fetch(
                """
                EXPLAIN (COSTS OFF)
                DELETE FROM external_review_reports p
                 USING external_review_requests r
                 WHERE p.request_id = r.request_id
                   AND r.request_state <> 'active'
                   AND p.status IN ('queued', 'in_progress')
                   AND p.received_at < now()
                """
            ),
        }
        assert all(explain_plans.values())
        revision_plan = [str(row["QUERY PLAN"]) for row in explain_plans["revision"]]
        assert all(" on market_storage_objects " not in line for line in revision_plan)
        assert any(
            "artifact_jobs_claim_idx" in str(row["QUERY PLAN"]) for row in explain_plans["runnable"]
        )
        assert any(
            "artifact_jobs_running_lease_idx" in str(row["QUERY PLAN"])
            for row in explain_plans["runnable"]
        )
        assert any(
            "outbox_events_delivery_idx" in str(row["QUERY PLAN"])
            for row in explain_plans["outbox"]
        )
        assert any(
            "outbox_events_running_lease_idx" in str(row["QUERY PLAN"])
            for row in explain_plans["outbox"]
        )
        assert any(
            "review_worker_heartbeats_expires_idx" in str(row["QUERY PLAN"])
            for row in explain_plans["heartbeat_prune"]
        )
        assert any(
            "external_review_reports_retention_idx" in str(row["QUERY PLAN"])
            for row in explain_plans["progress_prune"]
        )
        index_rows = await connection.fetch(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()"
        )
        indexes = {str(row["indexname"]) for row in index_rows}
        assert {
            "artifact_jobs_claim_idx",
            "artifact_jobs_running_lease_idx",
            "outbox_events_delivery_idx",
            "outbox_events_running_lease_idx",
            "review_worker_heartbeats_expires_idx",
            "external_review_reports_retention_idx",
        } <= indexes

        now = await connection.fetchval("SELECT now()")
        assert isinstance(now, datetime)
        await connection.execute(
            """
            INSERT INTO artifact_jobs (id, type, idempotency_key, available_at)
            VALUES ('worker-idle-job', 'precheck', 'worker-idle-job-once', $1)
            """,
            now - timedelta(seconds=1),
        )
        assert await artifact_repository.has_runnable_jobs(now=now)
        await connection.execute(
            """
            UPDATE artifact_jobs
               SET status = 'running', lease_expires_at = $1
             WHERE id = 'worker-idle-job'
            """,
            now - timedelta(seconds=1),
        )
        assert await artifact_repository.has_runnable_jobs(now=now)

        await artifact_repository.enqueue_outbox(
            {
                "event_type": "artifact_pending_review",
                "aggregate_type": "artifact",
                "aggregate_id": "worker-idle-artifact",
                "payload": {},
                "dedupe_key": "worker-idle-outbox-once",
            }
        )
        assert await artifact_repository.has_pending_outbox()
        await connection.execute(
            """
            UPDATE outbox_events
               SET status = 'running', lease_expires_at = $1
             WHERE dedupe_key = 'worker-idle-outbox-once'
            """,
            now - timedelta(seconds=1),
        )
        assert await artifact_repository.has_pending_outbox()
        await connection.execute(
            "UPDATE outbox_events SET lease_expires_at = NULL WHERE dedupe_key = $1",
            "worker-idle-outbox-once",
        )
        assert await artifact_repository.has_pending_outbox() is False
        assert await artifact_repository.claim_outbox("null-lease-worker", 1, 60) == []

        await artifact_repository.upsert_review_worker_heartbeat(
            worker_kind="artifact_worker",
            worker_id="retention-worker",
            components={"artifact_worker": {"ready": True}},
            ttl_seconds=60,
            capacity=1,
            active_count=0,
        )
        await connection.execute(
            """
            UPDATE review_worker_heartbeats
               SET observed_at = $1, expires_at = $2
             WHERE worker_kind = 'artifact_worker' AND worker_id = 'retention-worker'
            """,
            now - timedelta(days=8, seconds=60),
            now - timedelta(days=8),
        )
        assert (
            await artifact_repository.prune_expired_review_worker_heartbeats(
                now - timedelta(days=7)
            )
            == 1
        )
        assert (
            await connection.fetchrow(
                """
                SELECT 1 FROM review_worker_heartbeats
                 WHERE worker_kind = 'artifact_worker' AND worker_id = 'retention-worker'
                """
            )
            is None
        )
        counted_patch.stop()
        await _run_storage_revision_concurrency_scenario()


async def _run_storage_revision_concurrency_scenario() -> None:
    async with (
        isolated_database() as url,
        pg_connection(url) as first,
        pg_connection(url) as second,
    ):
        await first.execute(
            "INSERT INTO market_storage_profiles (id, name, backend, status) "
            "VALUES ('concurrency-profile', 'Concurrency fixture', 'local', 'retired')"
        )
        await first.executemany(
            """
            INSERT INTO market_storage_objects (
                id, purpose, profile_id, backend, namespace, object_key,
                size_bytes, sha256, content_type, status
            ) VALUES ($1, 'artifact-published', 'concurrency-profile', 'local', '', $2, 1, $3,
                      'application/zip', 'active')
            """,
            [
                ("concurrency-object-1", "object-1.zip", "1" * 64),
                ("concurrency-object-2", "object-2.zip", "2" * 64),
            ],
        )

        async def update_in_order(
            connection: asyncpg.Connection,
            first_id: str,
            second_id: str,
            marker: str,
        ) -> None:
            transaction = connection.transaction()
            await transaction.start()
            try:
                await connection.execute(
                    "UPDATE market_storage_objects SET sha256 = $1, updated_at = updated_at WHERE id = $2",
                    marker,
                    first_id,
                )
                await asyncio.sleep(0)
                await connection.execute(
                    "UPDATE market_storage_objects SET sha256 = $1, updated_at = updated_at WHERE id = $2",
                    marker,
                    second_id,
                )
                await transaction.commit()
            except BaseException:
                await transaction.rollback()
                raise

        await asyncio.wait_for(
            asyncio.gather(
                update_in_order(first, "concurrency-object-1", "concurrency-object-2", "a" * 64),
                update_in_order(second, "concurrency-object-2", "concurrency-object-1", "b" * 64),
            ),
            timeout=5,
        )


def test_postgres_superseding_submission_locks_artifact_before_plugin() -> None:
    asyncio.run(run_postgres_superseding_lock_order_scenario())


async def run_postgres_superseding_lock_order_scenario() -> None:
    async with (
        isolated_database() as url,
        pg_connection(url) as seed,
        pg_connection(url) as blocker,
        pg_connection(url) as observer,
        asyncpg.create_pool(url, min_size=1, max_size=1, init=_configure_json_codec) as pool,
    ):
        await _configure_json_codec(seed)
        await _configure_json_codec(blocker)
        await _configure_json_codec(observer)
        await seed_market(seed)
        await seed.execute(
            """UPDATE market_plugins
                  SET status='listed',
                      metadata='{"cdn_enabled":true,"cdn_generation":1}'::jsonb
                WHERE id='plugin-1'"""
        )
        artifact_lock_requested = asyncio.Event()
        observed_pool = ObservedPool(pool, asyncio.Event(), [], artifact_lock_requested)
        store = PgRedisMarketStore("postgresql://unused", "redis://unused", 60)
        setattr(store, "pool", observed_pool)
        repository = PgArtifactRepository(store)
        original = await repository.create_artifact(artifact_payload("a"))
        await seed.execute(
            "UPDATE plugin_artifacts SET review_status='changes_requested' WHERE id=$1",
            original["id"],
        )
        payload = artifact_payload("b")
        payload.update(id="artifact-superseding", supersedes_artifact_id=original["id"])

        blocker_transaction = blocker.transaction()
        await blocker_transaction.start()
        create_task: asyncio.Task[dict[str, Any]] | None = None
        committed = False
        try:
            await blocker.fetchval(
                "SELECT id FROM plugin_artifacts WHERE id=$1 AND plugin_id=$2 FOR UPDATE",
                original["id"],
                "plugin-1",
            )
            create_task = asyncio.create_task(
                repository.create_artifact(payload, submission_generation=1)
            )
            await asyncio.wait_for(artifact_lock_requested.wait(), timeout=5)
            assert (
                await observer.fetchval(
                    "SELECT id FROM market_plugins WHERE id=$1 FOR UPDATE NOWAIT", "plugin-1"
                )
                == "plugin-1"
            )
            await blocker_transaction.commit()
            committed = True
            created = await asyncio.wait_for(create_task, timeout=5)
            create_task = None
            assert created["id"] == "artifact-superseding"
            assert created["supersedes_artifact_id"] == original["id"]
            assert created["review_status"] == ReviewStatus.QUARANTINED.value
        finally:
            if create_task is not None and not create_task.done():
                create_task.cancel()
                await asyncio.gather(create_task, return_exceptions=True)
            if not committed:
                await blocker_transaction.rollback()


def test_postgres_unlist_retries_after_late_artifact_insert() -> None:
    asyncio.run(run_postgres_unlist_late_artifact_scenario())


async def run_postgres_unlist_late_artifact_scenario() -> None:
    async with (
        isolated_database() as url,
        pg_connection(url) as seed,
        pg_connection(url) as blocker,
        asyncpg.create_pool(url, min_size=1, max_size=2, init=_configure_json_codec) as pool,
    ):
        await _configure_json_codec(seed)
        await _configure_json_codec(blocker)
        await seed_market(seed)
        await seed.execute(
            """UPDATE market_plugins
                  SET status='listed', metadata='{"cdn_enabled":true,"cdn_generation":1}'::jsonb
                WHERE id='plugin-1'"""
        )
        plugin_lock_requested = asyncio.Event()
        artifact_scan_queries: list[str] = []
        observed_pool = ObservedPool(pool, plugin_lock_requested, artifact_scan_queries)
        store = PgRedisMarketStore("postgresql://unused", "redis://unused", 60)
        setattr(store, "pool", observed_pool)
        repository = PgArtifactRepository(store)

        blocker_transaction = blocker.transaction()
        await blocker_transaction.start()
        committed = False
        unlist_task: asyncio.Task[dict[str, Any] | None] | None = None
        try:
            await blocker.fetchval("SELECT id FROM market_plugins WHERE id='plugin-1' FOR UPDATE")
            unlist_task = asyncio.create_task(
                repository.unlist_plugin("plugin-1", "reviewer-1", "迟到制品测试")
            )
            await asyncio.wait_for(plugin_lock_requested.wait(), timeout=5)
            late = artifact_payload("l")
            late["id"] = "late-artifact"
            await blocker.execute(
                """INSERT INTO plugin_artifacts (
                        id, plugin_id, source_type, source_repo, archive_sha256,
                        size_bytes, quarantine_key, path_suffix
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)""",
                late["id"],
                late["plugin_id"],
                late["source_type"],
                late["source_repo"],
                late["archive_sha256"],
                late["size_bytes"],
                late["quarantine_key"],
                "deadbeef",
            )
            await blocker_transaction.commit()
            committed = True
            result = await asyncio.wait_for(unlist_task, timeout=5)
            unlist_task = None
            assert result is not None and result["status"] == "unlisted"
            late_row = await seed.fetchrow(
                "SELECT review_status FROM plugin_artifacts WHERE id='late-artifact'"
            )
            assert late_row and late_row["review_status"] == ReviewStatus.WITHDRAWN.value
            assert len(artifact_scan_queries) > 2
            assert any("FOR UPDATE" not in query.upper() for query in artifact_scan_queries)
        finally:
            if unlist_task is not None and not unlist_task.done():
                unlist_task.cancel()
                await asyncio.gather(unlist_task, return_exceptions=True)
            if not committed:
                await blocker_transaction.rollback()
