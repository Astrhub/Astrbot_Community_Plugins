from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from app.artifacts.models import (
    ExternalReviewPhase,
    ExternalReviewRequestState,
    ExternalReviewTerminalStatus,
    JobType,
    ReviewRunType,
)
from app.artifacts.observability import normalize_worker_heartbeat
from app.artifacts.repository import InMemoryArtifactRepository
from app.artifacts.runtime import _tool_health_projection, _worker_health_projection
from app.schema_migrations import apply_schema_migrations, discover_schema_migrations
from app.store import SCHEMA_SQL

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


def _request_payload(request_id: str, artifact_id: str, *, attempt: int = 1) -> dict:
    deadline = NOW + timedelta(seconds=2100)
    return {
        "request_id": request_id,
        "artifact_id": artifact_id,
        "attempt": attempt,
        "reviewer_id": "reviewer-lab-1",
        "policy_version_id": "policy-1",
        "source_snapshot": {"archive_sha256": "a" * 64},
        "target_snapshot": {"runtime_targets": []},
        "request_body": b'{"schema_version":"1.2"}',
        "request_sha256": "b" * 64,
        "queue_deadline_at": NOW + timedelta(seconds=1800),
        "deadline_at": deadline,
    }


def _report_payload(request_id: str, artifact_id: str, *, sequence: int, body: bytes) -> dict:
    import hashlib

    return {
        "request_id": request_id,
        "artifact_id": artifact_id,
        "sequence": sequence,
        "status": "in_progress",
        "body": body,
        "body_sha256": hashlib.sha256(body).hexdigest(),
    }


def test_external_review_enum_values_are_exposed() -> None:
    assert {"external_review_dispatch", "external_review_reconcile"} <= {
        item.value for item in JobType
    }
    assert {"archive_verify", "egress_observation", "triage_small_llm", "ocr_deep_review"} <= {
        item.value for item in ReviewRunType
    }
    assert "pending_dispatch" in {item.value for item in ExternalReviewPhase}
    assert "superseded" in {item.value for item in ExternalReviewRequestState}
    assert "external_review_timeout" in {item.value for item in ExternalReviewTerminalStatus}


def test_heartbeat_normalization_accepts_external_reviewer_fields() -> None:
    normalized = normalize_worker_heartbeat(
        worker_kind="external_reviewer",
        worker_id="reviewer-lab-1",
        components={
            "reviewer": {
                "ready": True,
                "reason": "",
                "version": "reviewer-v1",
                "data_updated_at": "",
            }
        },
        ttl_seconds=60,
        capacity=1,
        active_count=1,
        queue_length=3,
        sampled_at="2026-12-19T03:05:40Z",
        heartbeat_id="hb_01JCA0Q5V3W8R2M7X4B9T6K1D",
        instance_id="reviewer-lab-1-a",
        tool_versions={"static": "py-rules-v3", "yara": "astrbot-2026.12"},
        ruleset_updated_at="2026-12-01T00:00:00Z",
    )
    assert normalized["queue_length"] == 3
    assert normalized["heartbeat_id"] == "hb_01JCA0Q5V3W8R2M7X4B9T6K1D"
    assert normalized["instance_id"] == "reviewer-lab-1-a"
    assert normalized["tool_versions"] == {"static": "py-rules-v3", "yara": "astrbot-2026.12"}
    assert normalized["sampled_at"] == "2026-12-19T03:05:40Z"
    assert normalized["ruleset_updated_at"] == "2026-12-01T00:00:00Z"

    with pytest.raises(ValueError, match="review_worker_heartbeat_invalid"):
        normalize_worker_heartbeat(
            worker_kind="external_reviewer",
            worker_id="reviewer-lab-1",
            components={"reviewer": {"ready": True, "reason": "", "version": "", "data_updated_at": ""}},
            ttl_seconds=60,
            capacity=1,
            active_count=1,
            queue_length=100_001,
        )
    with pytest.raises(ValueError, match="review_worker_heartbeat_invalid"):
        normalize_worker_heartbeat(
            worker_kind="external_reviewer",
            worker_id="reviewer-lab-1",
            components={"reviewer": {"ready": True, "reason": "", "version": "", "data_updated_at": ""}},
            ttl_seconds=60,
            capacity=1,
            active_count=1,
            tool_versions={"bad-name": "v1"},
        )
    with pytest.raises(ValueError, match="review_worker_heartbeat_invalid"):
        normalize_worker_heartbeat(
            worker_kind="external_reviewer",
            worker_id="reviewer-lab-1",
            components={"clamav": {"ready": True, "reason": "", "version": "", "data_updated_at": ""}},
            ttl_seconds=60,
            capacity=1,
            active_count=1,
        )


def test_worker_projection_reports_queue_separately_and_lists_external_reviewer() -> None:
    heartbeats = [
        {
            "worker_kind": "artifact_worker",
            "worker_id": "artifact-worker-1",
            "live": True,
            "capacity": 4,
            "active_count": 1,
            "queue_length": 0,
            "observed_at": NOW.isoformat(),
        },
        {
            "worker_kind": "external_reviewer",
            "worker_id": "reviewer-lab-1",
            "live": True,
            "capacity": 1,
            "active_count": 1,
            "queue_length": 3,
            "observed_at": NOW.isoformat(),
        },
    ]
    workers = {item["kind"]: item for item in _worker_health_projection(heartbeats, heartbeat_error=False)}

    assert set(workers) == {"artifact_worker", "external_reviewer", "runtime_runner"}
    assert workers["external_reviewer"]["active_count"] == 1
    assert workers["external_reviewer"]["queue_length"] == 3
    assert workers["runtime_runner"]["reasons"] == ["runtime_runner_heartbeat_missing"]


def test_tool_projection_lists_remote_tools_without_worker_identity() -> None:
    tools = _tool_health_projection(
        {
            "components": {
                "runtime": {
                    "enabled": True,
                    "configured": True,
                    "ready": False,
                    "degraded": True,
                    "status": "degraded",
                    "reasons": ["health_unknown"],
                }
            }
        },
        {
            "archive_verify": {
                "ready": True,
                "version": "archive-verify-v1",
                "freshness": "not_applicable",
                "observed_at": NOW.isoformat(),
            }
        },
        {"version": "policy-v1"},
    )
    names = [item["name"] for item in tools]
    assert names == [
        "policy",
        "runtime",
        "llm",
        "clamav",
        "yara",
        "dependency",
        "archive_verify",
        "static_ast_graph",
        "yara_offline",
        "osv_dependency",
        "egress_observation",
        "triage_small_llm",
        "ocr_deep_review",
    ]
    assert {item["name"]: item for item in tools}["archive_verify"]["version"] == "archive-verify-v1"


def test_in_memory_external_review_request_and_reports_are_unique_per_artifact_and_sequence() -> None:
    repository = InMemoryArtifactRepository()

    async def scenario() -> dict:
        first = await repository.create_external_review_request(
            _request_payload("xrv_1", "artifact-1")
        )
        with pytest.raises(ValueError, match="runtime_dispatch_conflict"):
            await repository.create_external_review_request(
                _request_payload("xrv_2", "artifact-1", attempt=2)
            )
        updated = await repository.update_external_review_request(
            "xrv_1",
            expected_state="active",
            fields={"external_job_id": "job-9", "phase": "queued", "last_sequence": 1},
        )
        assert updated and updated["external_job_id"] == "job-9"
        body_one = b'{"sequence":1}'
        stored, created = await repository.store_external_review_report(
            _report_payload("xrv_1", "artifact-1", sequence=1, body=body_one)
        )
        repeated, created_again = await repository.store_external_review_report(
            _report_payload("xrv_1", "artifact-1", sequence=1, body=body_one)
        )
        with pytest.raises(ValueError, match="idempotency_key_conflict"):
            await repository.store_external_review_report(
                _report_payload("xrv_1", "artifact-1", sequence=1, body=b'{"sequence":1,"x":2}')
            )
        await repository.store_external_review_report(
            _report_payload("xrv_1", "artifact-1", sequence=2, body=b'{"sequence":2}')
        )
        reports = await repository.list_external_review_reports("xrv_1")
        superseded = await repository.update_external_review_request(
            "xrv_1",
            expected_state="active",
            fields={
                "request_state": "superseded",
                "superseded_reason": "retryable_failure",
                "finished_at": NOW,
            },
        )
        stale = await repository.update_external_review_request(
            "xrv_1",
            expected_state="active",
            fields={"phase": "failed"},
        )
        second = await repository.create_external_review_request(
            _request_payload("xrv_2", "artifact-1", attempt=2)
        )
        return {
            "first": first,
            "stored": stored,
            "repeated": repeated,
            "created": created,
            "created_again": created_again,
            "reports": reports,
            "superseded": superseded,
            "stale": stale,
            "second": second,
        }

    result = asyncio.run(scenario())

    assert result["first"]["request_state"] == "active"
    assert result["stored"]["sequence"] == 1
    assert result["created"] is True
    assert result["created_again"] is False
    assert result["repeated"]["body"] == b'{"sequence":1}'
    assert [item["sequence"] for item in result["reports"]] == [1, 2]
    assert result["superseded"]["request_state"] == "superseded"
    assert result["stale"] is None
    assert result["second"]["attempt"] == 2


def test_migration_027_applies_cleanly_and_enforces_unique_active_request() -> None:
    database_url = os.getenv("ASTRBOT_TEST_DATABASE_URL", "")
    if not database_url:
        pytest.skip("Set ASTRBOT_TEST_DATABASE_URL to run PostgreSQL migration test")
    asyncio.run(_run_migration_scenario(database_url))


async def _run_migration_scenario(url: str) -> None:
    connection = await asyncpg.connect(url)
    await connection.set_type_codec(
        "jsonb",
        schema="pg_catalog",
        encoder=json.dumps,
        decoder=json.loads,
    )
    transaction = connection.transaction()
    await transaction.start()
    try:
        await connection.execute("SET LOCAL search_path TO pg_temp")
        await connection.execute(SCHEMA_SQL)
        migrations = discover_schema_migrations()
        assert migrations[-1].version == "20261219_027_external_review_requests"
        await apply_schema_migrations(connection, migrations[:-1])
        await connection.execute(
            """
            INSERT INTO market_users (id, github_id, github_login, github_name, role)
            VALUES ('owner-1', '100', 'alice', 'Alice', 'user')
            """
        )
        await connection.execute(
            """
            INSERT INTO market_plugins (
                id, name, display_name, desc_text, author, repo,
                owner_user_id, owner_github_login, status
            ) VALUES (
                'plugin-1', 'astrbot_plugin_external', 'External',
                'External fixture', 'Alice',
                'https://github.com/alice/astrbot_plugin_external',
                'owner-1', 'alice', 'pending'
            )
            """
        )
        await connection.execute(
            """
            INSERT INTO plugin_artifacts (
                id, plugin_id, source_type, source_repo, archive_sha256,
                size_bytes, quarantine_key, path_suffix
            ) VALUES (
                'artifact-1', 'plugin-1', 'upload',
                'https://github.com/alice/astrbot_plugin_external',
                $1, 128, 'artifacts/artifact-1/source.zip', 'abcdef1234'
            )
            """,
            "a" * 64,
        )
        await connection.execute(
            """
            INSERT INTO review_policies (
                id, version, schema_version, status, is_default, policy, policy_sha256
            ) VALUES ('policy-1', 'v1', '1', 'draft', true, '{}'::jsonb, $1)
            """,
            "c" * 64,
        )
        await connection.execute(
            """
            INSERT INTO review_worker_heartbeats (
                worker_kind, worker_id, components, capacity, active_count, expires_at
            ) VALUES (
                'artifact_worker', 'legacy-worker',
                '{"artifact_worker":{"ready":true}}'::jsonb, 1, 0, now() + interval '1 hour'
            )
            """
        )
        assert await apply_schema_migrations(connection, migrations) == [
            "20261219_027_external_review_requests"
        ]
        assert await apply_schema_migrations(connection, migrations) == []

        # Widened worker_kind accepts external_reviewer while legacy rows stay readable.
        await connection.execute(
            """
            INSERT INTO review_worker_heartbeats (
                worker_kind, worker_id, components, capacity, active_count, queue_length,
                sampled_at, heartbeat_id, instance_id, tool_versions, ruleset_updated_at,
                expires_at
            ) VALUES (
                'external_reviewer', 'reviewer-1',
                '{"reviewer":{"ready":true}}'::jsonb, 1, 1, 3,
                now(), 'hb_1', 'instance-1', '{"static":"v1"}'::jsonb, now(),
                now() + interval '1 hour'
            )
            """
        )
        kinds = await connection.fetch(
            "SELECT worker_kind FROM review_worker_heartbeats ORDER BY worker_kind"
        )
        assert [str(row["worker_kind"]) for row in kinds] == [
            "artifact_worker",
            "external_reviewer",
        ]

        # Widened job/run type checks accept the new control plane values.
        await connection.execute(
            """
            INSERT INTO artifact_jobs (id, artifact_id, type, idempotency_key)
            VALUES ('job-ext-1', 'artifact-1', 'external_review_dispatch', 'job-ext-1-once')
            """
        )
        await connection.execute(
            """
            INSERT INTO artifact_jobs (id, artifact_id, type, idempotency_key)
            VALUES ('job-ext-2', 'artifact-1', 'external_review_reconcile', 'job-ext-2-once')
            """
        )
        await connection.execute(
            """
            INSERT INTO review_runs (id, artifact_id, type, status)
            VALUES
                ('run-archive', 'artifact-1', 'archive_verify', 'queued'),
                ('run-egress', 'artifact-1', 'egress_observation', 'queued'),
                ('run-triage', 'artifact-1', 'triage_small_llm', 'queued'),
                ('run-ocr', 'artifact-1', 'ocr_deep_review', 'queued')
            """
        )

        # One active request per artifact, unique (artifact_id, attempt), and immutable rounds.
        await connection.execute(
            """
            INSERT INTO external_review_requests (
                request_id, artifact_id, attempt, reviewer_id, policy_version_id,
                source_snapshot, target_snapshot, request_body, request_sha256,
                queue_deadline_at, deadline_at
            ) VALUES (
                'xrv_1', 'artifact-1', 1, 'reviewer-1', 'policy-1',
                '{}'::jsonb, '{}'::jsonb, $1, $2,
                now() + interval '1800 seconds', now() + interval '2100 seconds'
            )
            """,
            b"{}",
            "b" * 64,
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            async with connection.transaction():
                await connection.execute(
                    """
                    INSERT INTO external_review_requests (
                        request_id, artifact_id, attempt, reviewer_id, policy_version_id,
                        request_body, request_sha256, queue_deadline_at, deadline_at
                    ) VALUES (
                        'xrv_dup', 'artifact-1', 2, 'reviewer-1', 'policy-1',
                        $1, $2, now() + interval '1800 seconds', now() + interval '2100 seconds'
                    )
                    """,
                    b"{}",
                    "b" * 64,
                )
        await connection.execute(
            """
            INSERT INTO external_review_reports (
                request_id, sequence, artifact_id, status, body, body_sha256
            ) VALUES ('xrv_1', 1, 'artifact-1', 'in_progress', $1, $2)
            """,
            b'{"sequence":1}',
            "d" * 64,
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            async with connection.transaction():
                await connection.execute(
                    """
                    INSERT INTO external_review_reports (
                        request_id, sequence, artifact_id, status, body, body_sha256
                    ) VALUES ('xrv_1', 1, 'artifact-1', 'in_progress', $1, $2)
                    """,
                    b'{"sequence":1,"changed":true}',
                    "e" * 64,
                )
        await connection.execute(
            """
            UPDATE external_review_requests
               SET request_state = 'superseded', superseded_reason = 'retryable_failure',
                   superseded_at = now(), finished_at = now(), updated_at = now()
             WHERE request_id = 'xrv_1'
            """
        )
        await connection.execute(
            """
            INSERT INTO external_review_requests (
                request_id, artifact_id, attempt, reviewer_id, policy_version_id,
                request_body, request_sha256, queue_deadline_at, deadline_at
            ) VALUES (
                'xrv_2', 'artifact-1', 2, 'reviewer-1', 'policy-1',
                $1, $2, now() + interval '1800 seconds', now() + interval '2100 seconds'
            )
            """,
            b"{}",
            "b" * 64,
        )
    finally:
        await transaction.rollback()
        await connection.close()
