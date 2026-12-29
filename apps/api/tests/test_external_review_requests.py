from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import asyncpg

import httpx
import pytest

from app.artifacts.external_review import _parse_retry_after
from app.artifacts.external_review_contract import ProtocolError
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
from tests.support.services import database_url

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


@pytest.mark.parametrize(
    ("header", "expected"), [("1", 1), ("3600", 3600), ("0", 17), ("3601", 17), ("busy", 17)]
)
@pytest.mark.unit
def test_retry_after_prefers_valid_header_over_protocol_delay(header: str, expected: int) -> None:
    response = httpx.Response(429, headers={"Retry-After": header})
    error = ProtocolError(error_code="rate_limited", retry_after_seconds=17)
    assert _parse_retry_after(response, error) == expected


@pytest.mark.unit
def test_retry_after_without_usable_delay_leaves_backoff_to_worker() -> None:
    assert _parse_retry_after(httpx.Response(429), None) is None


@pytest.mark.unit
def test_external_review_enum_values_are_exposed() -> None:
    assert {"external_review_dispatch", "external_review_reconcile"} <= {
        item.value for item in JobType
    }
    assert {
        "archive_verify",
        "egress_observation",
        "decision_model",
        "triage_small_llm",
        "ocr_deep_review",
    } <= {item.value for item in ReviewRunType}
    assert "pending_dispatch" in {item.value for item in ExternalReviewPhase}
    assert "superseded" in {item.value for item in ExternalReviewRequestState}
    assert "external_review_timeout" in {item.value for item in ExternalReviewTerminalStatus}


@pytest.mark.unit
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

    valid = {
        "worker_kind": "external_reviewer",
        "worker_id": "reviewer-lab-1",
        "components": {
            "reviewer": {"ready": True, "reason": "", "version": "", "data_updated_at": ""}
        },
        "ttl_seconds": 60,
        "capacity": 1,
        "active_count": 1,
        "sampled_at": "2026-12-19T03:05:40Z",
        "heartbeat_id": "hb-01",
    }
    with pytest.raises(ValueError, match="review_worker_heartbeat_invalid"):
        normalize_worker_heartbeat(**{**valid, "queue_length": 100_001})
    with pytest.raises(ValueError, match="review_worker_heartbeat_invalid"):
        normalize_worker_heartbeat(**{**valid, "tool_versions": {"bad-name": "v1"}})
    with pytest.raises(ValueError, match="review_worker_heartbeat_invalid"):
        normalize_worker_heartbeat(
            **{
                **valid,
                "components": {
                    "clamav": {"ready": True, "reason": "", "version": "", "data_updated_at": ""}
                },
            }
        )
    with pytest.raises(ValueError, match="review_worker_heartbeat_invalid"):
        normalize_worker_heartbeat(**{**valid, "sampled_at": ""})
    with pytest.raises(ValueError, match="review_worker_heartbeat_invalid"):
        normalize_worker_heartbeat(**{**valid, "heartbeat_id": ""})


@pytest.mark.unit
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
    workers = {
        item["kind"]: item for item in _worker_health_projection(heartbeats, heartbeat_error=False)
    }

    assert set(workers) == {"artifact_worker", "external_reviewer", "runtime_runner"}
    assert workers["external_reviewer"]["active_count"] == 1
    assert workers["external_reviewer"]["queue_length"] == 3
    assert workers["runtime_runner"]["reasons"] == ["runtime_runner_heartbeat_missing"]


def _reviewer_heartbeat(ready: bool, *, live: bool = True, reason: str = "") -> dict:
    return {
        "worker_kind": "external_reviewer",
        "worker_id": "reviewer-1",
        "live": live,
        "capacity": 1,
        "active_count": 1,
        "queue_length": 2,
        "observed_at": NOW.isoformat(),
        "components": {
            "reviewer": {
                "ready": ready,
                "reason": reason,
                "version": "reviewer-v1",
                "data_updated_at": "",
            }
        },
    }


@pytest.mark.unit
def test_external_reviewer_projection_requires_live_ready_reviewer_component() -> None:
    def project(heartbeats):
        workers = _worker_health_projection(heartbeats, heartbeat_error=False)
        return {item["kind"]: item for item in workers}["external_reviewer"]

    ready = project([_reviewer_heartbeat(True)])
    assert ready["ready"] is True and ready["status"] == "ready"
    assert ready["reasons"] == []
    assert ready["active_count"] == 1 and ready["queue_length"] == 2

    mixed = project(
        [
            {**_reviewer_heartbeat(False, reason="reviewer_warming_up"), "worker_id": "r1"},
            {**_reviewer_heartbeat(True), "worker_id": "r2"},
        ]
    )
    assert mixed["ready"] is True and mixed["reasons"] == []
    assert mixed["live_instances"] == 2 and mixed["active_count"] == 2
    assert mixed["queue_length"] == 4

    missing = project(
        [
            {
                "worker_kind": "external_reviewer",
                "worker_id": "reviewer-1",
                "live": True,
                "capacity": 1,
                "active_count": 1,
                "queue_length": 2,
                "observed_at": NOW.isoformat(),
            }
        ]
    )
    assert missing["ready"] is False and missing["status"] == "degraded"
    assert missing["reasons"] == ["external_reviewer_not_ready"]
    assert missing["active_count"] == 1 and missing["queue_length"] == 2

    not_ready = project([_reviewer_heartbeat(False, reason="reviewer_warming_up")])
    assert not_ready["ready"] is False
    assert not_ready["reasons"] == ["reviewer_warming_up"]

    unnamed = project([_reviewer_heartbeat(False)])
    assert unnamed["reasons"] == ["external_reviewer_not_ready"]

    expired = project(
        [
            _reviewer_heartbeat(False, reason="reviewer_offline", live=False),
            _reviewer_heartbeat(True, live=False),
        ]
    )
    assert expired["live_instances"] == 0
    assert expired["ready"] is False
    assert expired["reasons"] == ["external_reviewer_heartbeat_stale"]
    assert expired["active_count"] == 0 and expired["queue_length"] == 0

    failed = {
        item["kind"]: item
        for item in _worker_health_projection([_reviewer_heartbeat(True)], heartbeat_error=True)
    }
    assert failed["external_reviewer"]["reasons"] == ["health_lookup_failed"]
    assert failed["artifact_worker"]["reasons"] == ["health_lookup_failed"]


@pytest.mark.unit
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
        "decision_model",
        "triage_small_llm",
        "ocr_deep_review",
        "pyright_typecheck",
    ]
    assert {item["name"]: item for item in tools}["archive_verify"][
        "version"
    ] == "archive-verify-v1"


@pytest.mark.unit
def test_in_memory_external_review_request_and_reports_are_unique_per_artifact_and_sequence() -> (
    None
):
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


@pytest.mark.unit
def test_in_memory_external_review_replays_validate_identity_and_reports() -> None:
    repository = InMemoryArtifactRepository()

    async def scenario() -> None:
        first = await repository.create_external_review_request(
            _request_payload("xrv_1", "artifact-1")
        )
        replay = await repository.create_external_review_request(
            _request_payload("xrv_1", "artifact-1")
        )
        assert replay == first
        with pytest.raises(ValueError, match="idempotency_key_conflict"):
            await repository.create_external_review_request(_request_payload("xrv_1", "artifact-2"))
        with pytest.raises(ValueError, match="runtime_dispatch_conflict"):
            await repository.create_external_review_request(_request_payload("xrv_2", "artifact-1"))
        await repository.update_external_review_request(
            "xrv_1",
            expected_state="active",
            fields={
                "request_state": "superseded",
                "superseded_reason": "retryable_failure",
                "finished_at": NOW,
            },
        )
        with pytest.raises(ValueError, match="runtime_dispatch_conflict"):
            await repository.create_external_review_request(_request_payload("xrv_3", "artifact-1"))
        second = await repository.create_external_review_request(
            _request_payload("xrv_2", "artifact-1", attempt=2)
        )
        assert second["attempt"] == 2
        body = b'{"sequence":1}'
        stored, created = await repository.store_external_review_report(
            _report_payload("xrv_2", "artifact-1", sequence=1, body=body)
        )
        assert created is True
        replay_report, created_again = await repository.store_external_review_report(
            _report_payload("xrv_2", "artifact-1", sequence=1, body=body)
        )
        assert replay_report == stored and created_again is False
        with pytest.raises(ValueError, match="idempotency_key_conflict"):
            await repository.store_external_review_report(
                _report_payload("xrv_2", "artifact-2", sequence=1, body=body)
            )
        forged = _report_payload("xrv_2", "artifact-1", sequence=1, body=body)
        with pytest.raises(ValueError, match="idempotency_key_conflict"):
            await repository.store_external_review_report(
                {**forged, "body": b'{"sequence":1,"different":true}'}
            )
        changed_summary = _report_payload("xrv_2", "artifact-1", sequence=1, body=body)
        changed_summary["status"] = "completed"
        with pytest.raises(ValueError, match="idempotency_key_conflict"):
            await repository.store_external_review_report(changed_summary)
        with pytest.raises(ValueError, match="external_review_update_invalid"):
            await repository.update_external_review_request(
                "xrv_2",
                expected_state="active",
                fields={"phase": "queued", "queue_deadline_at": NOW},
            )
        unchanged = await repository.get_external_review_request("xrv_2")
        assert unchanged and unchanged["phase"] == "pending_dispatch"
        with pytest.raises(ValueError, match="external_review_update_invalid"):
            await repository.update_external_review_request(
                "xrv_2", expected_state="active", fields={}
            )

    asyncio.run(scenario())


_HEARTBEAT_BASE = {
    "worker_kind": "external_reviewer",
    "worker_id": "reviewer-1",
    "components": {
        "reviewer": {"ready": True, "reason": "", "version": "v1", "data_updated_at": ""}
    },
    "ttl_seconds": 60,
    "capacity": 1,
    "active_count": 1,
    "instance_id": "instance-1",
    "tool_versions": {"static": "v1"},
    "ruleset_updated_at": "2026-12-01T00:00:00Z",
}


async def _send_heartbeat(
    repository, *, heartbeat_id: str, sampled_at: str, queue_length: int
) -> dict:
    return await repository.upsert_review_worker_heartbeat(
        **_HEARTBEAT_BASE,
        heartbeat_id=heartbeat_id,
        sampled_at=sampled_at,
        queue_length=queue_length,
    )


async def _exercise_heartbeat_replay(repository) -> None:
    first = await _send_heartbeat(
        repository,
        heartbeat_id="hb-1",
        sampled_at="2026-12-19T03:05:40+08:00",
        queue_length=2,
    )
    assert first["applied"] is True
    stored = (await repository.list_review_worker_heartbeats())[0]
    assert stored["heartbeat_id"] == "hb-1"
    assert stored["sampled_at"] == "2026-12-18T19:05:40Z"
    assert stored["ruleset_updated_at"] == "2026-12-01T00:00:00Z"
    assert stored["queue_length"] == 2
    assert stored["expires_at"]

    for heartbeat_id, sampled_at, queue_length, expected_reason in (
        ("hb-1", "2026-12-19T03:06:40+08:00", 9, "replayed"),
        ("hb-2", "2026-12-19T03:05:40+08:00", 7, "stale_sample"),
        ("hb-3", "2026-12-19T03:04:40+08:00", 5, "stale_sample"),
    ):
        rejected = await _send_heartbeat(
            repository,
            heartbeat_id=heartbeat_id,
            sampled_at=sampled_at,
            queue_length=queue_length,
        )
        assert rejected == {"applied": False, "reason": expected_reason}
        assert await repository.list_review_worker_heartbeats() == [stored]

    fresh = await _send_heartbeat(
        repository,
        heartbeat_id="hb-4",
        sampled_at="2026-12-19T03:07:40+08:00",
        queue_length=4,
    )
    assert fresh["applied"] is True
    updated = (await repository.list_review_worker_heartbeats())[0]
    assert updated["heartbeat_id"] == "hb-4"
    assert updated["sampled_at"] == "2026-12-18T19:07:40Z"
    assert updated["queue_length"] == 4

    legacy = await repository.upsert_review_worker_heartbeat(
        worker_kind="artifact_worker",
        worker_id="worker-1",
        components={
            "artifact_worker": {"ready": True, "reason": "", "version": "", "data_updated_at": ""}
        },
        ttl_seconds=30,
        capacity=2,
        active_count=1,
    )
    assert legacy["worker_kind"] == "artifact_worker"
    assert "applied" not in legacy
    assert len(await repository.list_review_worker_heartbeats()) == 2


@pytest.mark.integration
def test_external_reviewer_heartbeat_rejects_replay_and_stale_sample_against_postgres() -> None:
    asyncio.run(_run_heartbeat_replay_scenario(database_url()))


async def _run_heartbeat_replay_scenario(url: str) -> None:
    from app.artifacts.repository import PgArtifactRepository
    from test_advanced_artifact_postgres import RepositoryStore, begin_test_transaction

    connection, transaction = await begin_test_transaction(url)
    try:
        repository = PgArtifactRepository(RepositoryStore(connection))
        await _exercise_heartbeat_replay(repository)
    finally:
        await transaction.rollback()
        await connection.close()


@pytest.mark.unit
def test_external_reviewer_heartbeat_rejects_replay_and_stale_sample_in_memory() -> None:
    asyncio.run(_exercise_heartbeat_replay(InMemoryArtifactRepository()))


@pytest.mark.integration
def test_external_review_runtime_constraints_against_postgres() -> None:
    asyncio.run(_run_external_review_runtime_constraints_scenario(database_url()))


async def _insert_external_review_request(
    connection: asyncpg.Connection, payload: dict[str, object]
) -> None:
    await connection.execute(
        """
        INSERT INTO external_review_requests (
            request_id, artifact_id, attempt, reviewer_id, policy_version_id,
            source_snapshot, target_snapshot, request_body, request_sha256,
            queued_at, queue_deadline_at, deadline_at
        ) VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8, $9, $10, $11, $12)
        """,
        payload["request_id"],
        payload["artifact_id"],
        payload["attempt"],
        payload["reviewer_id"],
        payload["policy_version_id"],
        payload["source_snapshot"],
        payload["target_snapshot"],
        payload["request_body"],
        payload["request_sha256"],
        NOW,
        payload["queue_deadline_at"],
        payload["deadline_at"],
    )


async def _insert_external_review_report(
    connection: asyncpg.Connection, payload: dict[str, object]
) -> None:
    await connection.execute(
        """
        INSERT INTO external_review_reports (
            request_id, sequence, artifact_id, status, body, body_sha256
        ) VALUES ($1, $2, $3, $4, $5, $6)
        """,
        payload["request_id"],
        payload["sequence"],
        payload["artifact_id"],
        payload["status"],
        payload["body"],
        payload["body_sha256"],
    )


async def _insert_review_run(
    connection: asyncpg.Connection, run_id: str, artifact_id: str, run_type: str
) -> None:
    await connection.execute(
        """
        INSERT INTO review_runs (id, artifact_id, type, status, idempotency_key)
        VALUES ($1, $2, $3, 'queued', $4)
        """,
        run_id,
        artifact_id,
        run_type,
        f"{run_id}:once",
    )


async def _insert_author_rereview_request(
    connection: asyncpg.Connection,
    request_id: str,
    request_key: str,
    *,
    mode: str,
    request_sha256: str,
) -> None:
    from uuid import UUID

    await connection.execute(
        """
        INSERT INTO author_rereview_requests (
            id, actor_id, request_key, plugin_id, target_id,
            listing_version, listing_version_updated_at, state, mode, request_sha256
        ) VALUES ($1, 'owner-1', $2, 'plugin-1', 'artifact-1', 'v1.0.0', now(), 'completed', $3, $4)
        """,
        request_id,
        UUID(request_key),
        mode,
        request_sha256,
    )


async def _run_external_review_runtime_constraints_scenario(url: str) -> None:
    from test_advanced_artifact_postgres import begin_test_transaction, seed_market

    connection, transaction = await begin_test_transaction(url)
    try:
        await seed_market(connection)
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
            INSERT INTO plugin_artifacts (
                id, plugin_id, source_type, source_repo, archive_sha256,
                size_bytes, quarantine_key, path_suffix, policy_version_id
            ) VALUES (
                'artifact-1', 'plugin-1', 'upload',
                'https://github.com/alice/astrbot_plugin_advanced', $1,
                128, 'artifacts/artifact-1/source.zip', 'abcdef1234', 'policy-1'
            )
            """,
            "a" * 64,
        )

        for job_id, job_type in (
            ("job-ext-dispatch", "external_review_dispatch"),
            ("job-ext-reconcile", "external_review_reconcile"),
        ):
            await connection.execute(
                """
                INSERT INTO artifact_jobs (id, artifact_id, type, idempotency_key)
                VALUES ($1, 'artifact-1', $2, $3)
                """,
                job_id,
                job_type,
                f"{job_id}:once",
            )
        job_types = await connection.fetch(
            "SELECT type FROM artifact_jobs WHERE artifact_id = 'artifact-1' ORDER BY type"
        )
        assert [str(row["type"]) for row in job_types] == [
            "external_review_dispatch",
            "external_review_reconcile",
        ]

        valid_run_types = (
            "archive_verify",
            "egress_observation",
            "decision_model",
            "triage_small_llm",
            "ocr_deep_review",
            "pyright_typecheck",
        )
        for index, run_type in enumerate(valid_run_types):
            await _insert_review_run(connection, f"run-ext-{index}", "artifact-1", run_type)
        run_types = await connection.fetch(
            "SELECT type FROM review_runs WHERE artifact_id = 'artifact-1' ORDER BY id"
        )
        assert {str(row["type"]) for row in run_types} == set(valid_run_types)

        await _insert_external_review_request(
            connection, _request_payload("xrv-1", "artifact-1", attempt=1)
        )
        with pytest.raises(asyncpg.exceptions.UniqueViolationError):
            async with connection.transaction():
                await _insert_external_review_request(
                    connection, _request_payload("xrv-active-conflict", "artifact-1", attempt=2)
                )

        await connection.execute(
            """
            UPDATE external_review_requests
               SET request_state = 'superseded', superseded_reason = 'retryable_failure',
                   superseded_at = now(), finished_at = now(), updated_at = now()
             WHERE request_id = 'xrv-1'
            """
        )
        with pytest.raises(asyncpg.exceptions.UniqueViolationError):
            async with connection.transaction():
                await _insert_external_review_request(
                    connection, _request_payload("xrv-attempt-reuse", "artifact-1", attempt=1)
                )
        await _insert_external_review_request(
            connection, _request_payload("xrv-2", "artifact-1", attempt=2)
        )
        requests = await connection.fetch(
            """
            SELECT request_id, attempt, request_state
              FROM external_review_requests
             WHERE artifact_id = 'artifact-1'
             ORDER BY attempt
            """
        )
        assert [(row["request_id"], row["attempt"], row["request_state"]) for row in requests] == [
            ("xrv-1", 1, "superseded"),
            ("xrv-2", 2, "active"),
        ]

        report = _report_payload("xrv-2", "artifact-1", sequence=1, body=b'{"sequence":1}')
        await _insert_external_review_report(connection, report)
        with pytest.raises(asyncpg.exceptions.UniqueViolationError):
            async with connection.transaction():
                changed = _report_payload(
                    "xrv-2", "artifact-1", sequence=1, body=b'{"changed":true}'
                )
                await _insert_external_review_report(connection, changed)
        assert (
            await connection.fetchval(
                """
            SELECT count(*)
              FROM external_review_reports
             WHERE request_id = 'xrv-2' AND sequence = 1
            """
            )
            == 1
        )

        with pytest.raises(asyncpg.exceptions.CheckViolationError):
            async with connection.transaction():
                await _insert_review_run(
                    connection, "run-invalid-type", "artifact-1", "pyright_unknown"
                )

        with pytest.raises(asyncpg.exceptions.CheckViolationError):
            async with connection.transaction():
                await _insert_author_rereview_request(
                    connection,
                    "rereview-invalid-mode",
                    "00000000-0000-0000-0000-000000000001",
                    mode="invalid_mode",
                    request_sha256="a" * 64,
                )
        with pytest.raises(asyncpg.exceptions.CheckViolationError):
            async with connection.transaction():
                await _insert_author_rereview_request(
                    connection,
                    "rereview-invalid-digest",
                    "00000000-0000-0000-0000-000000000002",
                    mode="upload_new",
                    request_sha256="not-a-digest",
                )
        assert (
            await connection.fetchval(
                """
            SELECT count(*)
              FROM author_rereview_requests
             WHERE id IN ('rereview-invalid-mode', 'rereview-invalid-digest')
            """
            )
            == 0
        )
    finally:
        await transaction.rollback()
        await connection.close()
