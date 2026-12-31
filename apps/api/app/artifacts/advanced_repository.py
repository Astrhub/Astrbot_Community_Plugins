from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

import math
import asyncpg

from asyncpg.pool import PoolConnectionProxy
from .manual_review import REVIEW_JOB_TYPES
from .models import (
    ArtifactErrorCode,
    DecisionAction,
    FindingStatus,
    JobStatus,
    JobType,
    ReviewCommentEventType,
    ReviewPolicyEventAction,
    ReviewPolicyStatus,
    ReviewStatus,
    RuntimeDispatchStatus,
    TERMINAL_REVIEW_STATUSES,
    new_domain_id,
)
from .observability import (
    METRIC_JOB_STATUSES,
    METRIC_RUN_STATUSES,
    normalize_worker_heartbeat,
    percentile_cont,
    timestamp,
)

ConnectionLike = asyncpg.Connection | PoolConnectionProxy


_EXTERNAL_REVIEW_UPDATE_FIELDS = frozenset(
    {
        "external_job_id",
        "phase",
        "request_state",
        "last_sequence",
        "queued_at",
        "started_at",
        "last_heartbeat_at",
        "last_reconciled_at",
        "next_reconcile_at",
        "reconcile_backoff_seconds",
        "execution_deadline_at",
        "finished_at",
        "terminal_status",
        "terminal_reason",
        "superseded_at",
        "superseded_by_request_id",
        "superseded_reason",
        "target_snapshot",
    }
)
_EXTERNAL_REVIEW_JOB_TYPES = (
    JobType.EXTERNAL_REVIEW_DISPATCH.value,
    JobType.EXTERNAL_REVIEW_RECONCILE.value,
)
_DEFAULT_EXECUTION_TIMEOUT_SECONDS = 300
_DEFAULT_HEARTBEAT_STALE_SECONDS = 60
_VALID_FINDING_SOURCES = frozenset(
    {
        "precheck",
        "static",
        "runtime",
        "llm",
        "clamav",
        "yara",
        "dependency",
        "reviewer",
        "system",
    }
)

_REVIEWER_CORRELATION_EVIDENCE_KEYS = frozenset({"verification", "egress", "dependency"})


def _merge_finding_correlation(previous: Any, incoming: Any) -> dict[str, Any]:
    merged = {
        key: deepcopy(value)
        for key, value in dict(previous or {}).items()
        if key not in _REVIEWER_CORRELATION_EVIDENCE_KEYS
    }
    incoming_map = dict(incoming or {})
    for key in ("verification", "egress", "dependency"):
        if key in incoming_map:
            merged[key] = deepcopy(incoming_map[key])
    return merged


def _external_finding_source_for_run(run_type: str) -> str:
    if run_type in {"precheck", "archive_verify"}:
        return "precheck"
    if run_type in {"runtime", "egress_observation"}:
        return "runtime"
    if run_type in {"triage_small_llm", "ocr_deep_review"} or run_type.startswith("llm_"):
        return "llm"
    if run_type in {"clamav", "yara", "dependency"}:
        return run_type
    return "static"


def _effective_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _extract_target_int(target_snapshot: Mapping[str, Any], key: str, default: int) -> int:
    raw = target_snapshot.get(key)
    if raw is None and isinstance(target_snapshot.get("time_limits"), Mapping):
        raw = target_snapshot["time_limits"].get(key)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _evidence_attr(evidence: Any, name: str, default: Any = None) -> Any:
    if evidence is None:
        return default
    if isinstance(evidence, Mapping):
        return evidence.get(name, default)
    return getattr(evidence, name, default)


def _extract_external_job_id(report: Mapping[str, Any]) -> str:
    direct = str(report.get("external_job_id") or "").strip()
    if direct:
        return direct
    progress = report.get("progress")
    if isinstance(progress, Mapping):
        nested = str(progress.get("external_job_id") or "").strip()
        if nested:
            return nested
    return ""


def _duplicate_report_reason(request_row: Mapping[str, Any], status: str) -> str:
    if str(request_row.get("request_state") or "") == "terminal":
        return "already_terminal"
    if status in {"queued", "in_progress"}:
        return "duplicate_in_progress"
    return "duplicate"


def _validate_report_identity(
    request_row: Mapping[str, Any],
    *,
    attempt: int,
    report: Mapping[str, Any],
) -> None:
    if int(request_row["attempt"]) != int(attempt):
        raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_CONFLICT.value)
    report_artifact_id = str(report.get("artifact_id") or "")
    if report_artifact_id and report_artifact_id != str(request_row["artifact_id"]):
        raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_CONFLICT.value)
    report_policy_id = str(report.get("policy_version_id") or "")
    if report_policy_id and report_policy_id != str(request_row["policy_version_id"]):
        raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_CONFLICT.value)


def _resolve_progress_updates(
    request_row: Mapping[str, Any],
    *,
    status: str,
    report: Mapping[str, Any],
    now_dt: datetime,
) -> dict[str, Any]:
    progress_value = report.get("progress")
    progress: Mapping[str, Any] = progress_value if isinstance(progress_value, Mapping) else {}
    raw_phase = str(progress.get("phase") or "").strip()
    if raw_phase not in {"queued", "running"}:
        raw_phase = "queued" if status == "queued" else "running"

    target_snapshot = deepcopy(dict(request_row.get("target_snapshot") or {}))
    existing_started = _as_datetime(request_row.get("started_at"))
    existing_execution_deadline = _as_datetime(request_row.get("execution_deadline_at"))
    existing_queued = _as_datetime(request_row.get("queued_at")) or now_dt
    deadline_at = _as_datetime(request_row.get("deadline_at")) or now_dt

    started_at = existing_started
    execution_deadline_at = existing_execution_deadline
    if raw_phase == "queued":
        # Queueing never sets started_at or consumes execution budget; if already running, keep existing.
        if existing_started is not None:
            raw_phase = "running"
            target_snapshot["queue_position"] = None
        else:
            queue_position = progress.get("queue_position")
            target_snapshot["queue_position"] = (
                int(queue_position) if queue_position is not None else None
            )
    else:
        target_snapshot["queue_position"] = None
        if started_at is None:
            reported_started = _as_datetime(progress.get("started_at")) or now_dt
            started_at = max(existing_queued, reported_started)
            execution_timeout = _extract_target_int(
                target_snapshot,
                "execution_timeout_seconds",
                _DEFAULT_EXECUTION_TIMEOUT_SECONDS,
            )
            computed_deadline = started_at + timedelta(seconds=execution_timeout)
            execution_deadline_at = min(computed_deadline, deadline_at)

    reported_heartbeat = _as_datetime(progress.get("last_heartbeat_at")) or now_dt
    existing_heartbeat = _as_datetime(request_row.get("last_heartbeat_at"))
    last_heartbeat_at = (
        max(existing_heartbeat, reported_heartbeat)
        if existing_heartbeat is not None
        else reported_heartbeat
    )
    external_job_id = _extract_external_job_id(report) or str(
        request_row.get("external_job_id") or ""
    )
    return {
        "phase": raw_phase,
        "started_at": started_at,
        "execution_deadline_at": execution_deadline_at,
        "last_heartbeat_at": last_heartbeat_at,
        "external_job_id": external_job_id,
        "target_snapshot": target_snapshot,
    }


def _next_attempt_fields(
    current_request: Mapping[str, Any],
    next_attempt_payload: Mapping[str, Any],
    *,
    now_dt: datetime,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    request_data = (
        next_attempt_payload["request"]
        if isinstance(next_attempt_payload.get("request"), Mapping)
        else next_attempt_payload
    )
    new_request_id = str(request_data["request_id"])
    new_attempt = int(request_data.get("attempt") or (int(current_request["attempt"]) + 1))
    # Preserve the original deadline_at; automatic retries must never extend the total deadline.
    deadline_at = _as_datetime(current_request["deadline_at"]) or now_dt
    raw_queue_deadline = _as_datetime(request_data.get("queue_deadline_at")) or deadline_at
    queued_at = _as_datetime(request_data.get("queued_at")) or now_dt
    if queued_at > deadline_at:
        queued_at = deadline_at
    queue_deadline_at = min(max(raw_queue_deadline, queued_at), deadline_at)
    new_request = {
        "request_id": new_request_id,
        "artifact_id": str(request_data.get("artifact_id") or current_request["artifact_id"]),
        "attempt": new_attempt,
        "reviewer_id": str(request_data.get("reviewer_id") or current_request["reviewer_id"]),
        "policy_version_id": str(
            request_data.get("policy_version_id") or current_request["policy_version_id"]
        ),
        "source_snapshot": deepcopy(
            dict(
                request_data.get("source_snapshot") or current_request.get("source_snapshot") or {}
            )
        ),
        "target_snapshot": deepcopy(
            dict(
                request_data.get("target_snapshot") or current_request.get("target_snapshot") or {}
            )
        ),
        "request_body": bytes(request_data["request_body"]),
        "request_sha256": str(request_data["request_sha256"]),
        "phase": str(request_data.get("phase") or "pending_dispatch"),
        "queued_at": queued_at,
        "queue_deadline_at": queue_deadline_at,
        "deadline_at": deadline_at,
    }
    job_payload_raw = next_attempt_payload.get("job_payload")
    if isinstance(job_payload_raw, Mapping):
        job_payload = dict(job_payload_raw)
    else:
        job_payload = {
            "request_id": new_request_id,
            "attempt": new_attempt,
            "reviewer_id": new_request["reviewer_id"],
            "policy_version_id": new_request["policy_version_id"],
        }
    job_key = str(
        next_attempt_payload.get("idempotency_key") or f"external-dispatch:{new_request_id}"
    )
    return new_request, job_payload, job_key


def _route_job_spec(
    *,
    artifact_id: str,
    policy_version_id: str,
    request_id: str,
    terminal_status: str,
) -> tuple[str, dict[str, Any]]:
    route_key = f"route:{artifact_id}:{policy_version_id}:{request_id}"
    payload = {
        "stage": "routing",
        "tool_version": "routing-v1",
        "request_id": request_id,
        "terminal_status": terminal_status,
    }
    return route_key, payload


def _is_external_request_due(row: Mapping[str, Any], now_dt: datetime) -> bool:
    if str(row.get("request_state") or "") != "active":
        return False
    phase = str(row.get("phase") or "")
    deadline_at = _as_datetime(row.get("deadline_at"))
    if deadline_at is not None and deadline_at <= now_dt:
        return True
    queue_deadline_at = _as_datetime(row.get("queue_deadline_at"))
    if phase in {"pending_dispatch", "queued"} and (
        queue_deadline_at is not None and queue_deadline_at <= now_dt
    ):
        return True
    execution_deadline_at = _as_datetime(row.get("execution_deadline_at"))
    if phase == "running" and (
        execution_deadline_at is not None and execution_deadline_at <= now_dt
    ):
        return True
    if phase in {"queued", "running"}:
        next_reconcile_at = _as_datetime(row.get("next_reconcile_at"))
        if next_reconcile_at is None or next_reconcile_at <= now_dt:
            return True
        last_heartbeat_at = _as_datetime(row.get("last_heartbeat_at"))
        if last_heartbeat_at is not None:
            target_snapshot_value = row.get("target_snapshot")
            target_snapshot: Mapping[str, Any] = (
                target_snapshot_value if isinstance(target_snapshot_value, Mapping) else {}
            )
            stale_seconds = _extract_target_int(
                target_snapshot,
                "heartbeat_stale_seconds",
                _DEFAULT_HEARTBEAT_STALE_SECONDS,
            )
            if last_heartbeat_at + timedelta(seconds=stale_seconds) <= now_dt:
                return True
    return False


def _validate_external_review_update_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    if not fields or any(key not in _EXTERNAL_REVIEW_UPDATE_FIELDS for key in fields):
        raise ValueError("external_review_update_invalid")
    return dict(fields)


def _validate_external_review_request_replay(
    existing: Mapping[str, Any], payload: Mapping[str, Any]
) -> None:
    if (
        str(existing["request_id"]) != str(payload["request_id"])
        or str(existing["artifact_id"]) != str(payload["artifact_id"])
        or int(existing["attempt"]) != int(payload["attempt"])
        or str(existing["reviewer_id"]) != str(payload["reviewer_id"])
        or str(existing["policy_version_id"]) != str(payload["policy_version_id"])
        or bytes(existing["request_body"]) != bytes(payload["request_body"])
        or str(existing["request_sha256"]) != str(payload["request_sha256"])
    ):
        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)


def _validate_external_review_report_replay(
    existing: Mapping[str, Any], payload: Mapping[str, Any]
) -> None:
    if (
        bytes(existing["body"]) != bytes(payload["body"])
        or str(existing["body_sha256"]) != str(payload["body_sha256"])
        or str(existing["artifact_id"]) != str(payload["artifact_id"])
        or str(existing["status"]) != str(payload["status"])
    ):
        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)


class PgAdvancedReviewRepositoryMixin:
    store: Any

    async def create_review_policy(
        self,
        payload: Mapping[str, Any],
        event: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                existing = await connection.fetchrow(
                    "SELECT * FROM review_policies WHERE version = $1 FOR UPDATE",
                    payload["version"],
                )
                if existing:
                    if (
                        str(existing["policy_sha256"]) != str(payload["policy_sha256"])
                        or str(existing["schema_version"]) != str(payload["schema_version"])
                        or str(existing["base_policy_id"] or "")
                        != str(payload.get("base_policy_id") or "")
                    ):
                        raise ValueError(ArtifactErrorCode.REVIEW_POLICY_VERSION_CONFLICT.value)
                    row = existing
                else:
                    row = await connection.fetchrow(
                        """
                        INSERT INTO review_policies (
                            id, version, schema_version, status, is_default, policy,
                            policy_sha256, base_policy_id, created_by_user_id,
                            created_by_nickname, validation_summary, validated_at,
                            activated_at, retired_at
                        )
                        VALUES (
                            $1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9, $10,
                            $11::jsonb, $12::timestamptz, $13::timestamptz, $14::timestamptz
                        )
                        RETURNING *
                        """,
                        payload.get("id") or new_domain_id("policy"),
                        payload["version"],
                        payload["schema_version"],
                        payload.get("status", ReviewPolicyStatus.DRAFT.value),
                        bool(payload.get("is_default", True)),
                        dict(payload.get("policy") or {}),
                        payload["policy_sha256"],
                        payload.get("base_policy_id"),
                        payload.get("created_by_user_id"),
                        payload.get("created_by_nickname", ""),
                        dict(payload.get("validation_summary") or {}),
                        _as_datetime(payload.get("validated_at")),
                        _as_datetime(payload.get("activated_at")),
                        _as_datetime(payload.get("retired_at")),
                    )
                if event:
                    await self._insert_review_policy_event(connection, str(row["id"]), event)
        return _record(row)

    async def get_review_policy(self, policy_id: str) -> dict[str, Any] | None:
        row = await self._advanced_pool().fetchrow(
            "SELECT * FROM review_policies WHERE id = $1",
            policy_id,
        )
        return _record(row) if row else None

    async def get_active_review_policy(self) -> dict[str, Any] | None:
        row = await self._advanced_pool().fetchrow(
            """
            SELECT * FROM review_policies
             WHERE status = 'active'
               AND is_default
          ORDER BY activated_at DESC, created_at DESC
             LIMIT 1
            """
        )
        return _record(row) if row else None

    async def list_review_policies(self, limit: int, offset: int) -> list[dict[str, Any]]:
        rows = await self._advanced_pool().fetch(
            """
            SELECT * FROM review_policies
          ORDER BY created_at DESC, id DESC
             LIMIT $1 OFFSET $2
            """,
            limit,
            offset,
        )
        return [_record(row) for row in rows]

    async def upsert_review_worker_heartbeat(
        self,
        *,
        worker_kind: str,
        worker_id: str,
        components: Mapping[str, Any],
        ttl_seconds: int,
        capacity: int,
        active_count: int,
        queue_length: int = 0,
        sampled_at: Any = None,
        heartbeat_id: str = "",
        instance_id: str = "",
        tool_versions: Mapping[str, Any] | None = None,
        ruleset_updated_at: Any = None,
    ) -> dict[str, Any]:
        heartbeat = normalize_worker_heartbeat(
            worker_kind=worker_kind,
            worker_id=worker_id,
            components=components,
            ttl_seconds=ttl_seconds,
            capacity=capacity,
            active_count=active_count,
            queue_length=queue_length,
            sampled_at=sampled_at,
            heartbeat_id=heartbeat_id,
            instance_id=instance_id,
            tool_versions=tool_versions,
            ruleset_updated_at=ruleset_updated_at,
        )
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    INSERT INTO review_worker_heartbeats (
                        worker_kind, worker_id, components, capacity, active_count,
                        queue_length, sampled_at, heartbeat_id, instance_id, tool_versions,
                        ruleset_updated_at, observed_at, expires_at, updated_at
                    )
                    VALUES (
                        $1, $2, $3::jsonb, $4, $5, $6, $7::timestamptz, $8, $9, $10::jsonb,
                        $11::timestamptz, now(), now() + ($12 * interval '1 second'), now()
                    )
                    ON CONFLICT (worker_kind, worker_id) DO UPDATE
                       SET components = EXCLUDED.components,
                           capacity = EXCLUDED.capacity,
                           active_count = EXCLUDED.active_count,
                           queue_length = EXCLUDED.queue_length,
                           sampled_at = EXCLUDED.sampled_at,
                           heartbeat_id = EXCLUDED.heartbeat_id,
                           instance_id = EXCLUDED.instance_id,
                           tool_versions = EXCLUDED.tool_versions,
                           ruleset_updated_at = EXCLUDED.ruleset_updated_at,
                           observed_at = now(),
                           expires_at = now() + ($12 * interval '1 second'),
                           updated_at = now()
                       WHERE (
                           EXCLUDED.worker_kind <> 'external_reviewer'
                           OR (
                               review_worker_heartbeats.heartbeat_id IS DISTINCT FROM EXCLUDED.heartbeat_id
                               AND (
                                   review_worker_heartbeats.sampled_at IS NULL
                                   OR EXCLUDED.sampled_at > review_worker_heartbeats.sampled_at
                               )
                           )
                       )
                    RETURNING *
                    """,
                    heartbeat["worker_kind"],
                    heartbeat["worker_id"],
                    heartbeat["components"],
                    heartbeat["capacity"],
                    heartbeat["active_count"],
                    heartbeat["queue_length"],
                    timestamp(heartbeat["sampled_at"]),
                    heartbeat["heartbeat_id"],
                    heartbeat["instance_id"],
                    heartbeat["tool_versions"],
                    timestamp(heartbeat["ruleset_updated_at"]),
                    heartbeat["ttl_seconds"],
                )
                if heartbeat["worker_kind"] == "external_reviewer":
                    if row is None:
                        existing = await connection.fetchrow(
                            """
                            SELECT heartbeat_id, sampled_at
                              FROM review_worker_heartbeats
                             WHERE worker_kind = $1 AND worker_id = $2
                            """,
                            heartbeat["worker_kind"],
                            heartbeat["worker_id"],
                        )
                        reason = (
                            "replayed"
                            if existing
                            and str(existing["heartbeat_id"]) == heartbeat["heartbeat_id"]
                            else "stale_sample"
                        )
                        return {"applied": False, "reason": reason}
                    return {**_record(row), "applied": True, "reason": ""}
                return _record(row)

    async def prune_expired_review_worker_heartbeats(self, older_than: datetime) -> int:
        """Delete review worker heartbeats that expired before the retention cutoff."""
        result = await self._advanced_pool().execute(
            "DELETE FROM review_worker_heartbeats WHERE expires_at < $1::timestamptz",
            older_than,
        )
        return int(str(result).rsplit(" ", 1)[-1])

    async def list_review_worker_heartbeats(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self._advanced_pool().fetch(
            """
            SELECT *, expires_at > now() AS live
              FROM review_worker_heartbeats
          ORDER BY worker_kind ASC, live DESC, observed_at DESC, worker_id ASC
             LIMIT $1
            """,
            max(1, min(int(limit), 100)),
        )
        return [_record(row) for row in rows]

    async def list_latest_review_tool_runs(self) -> list[dict[str, Any]]:
        rows = await self._advanced_pool().fetch(
            """
            SELECT DISTINCT ON (type)
                   type, status, tool_name, tool_version, ruleset_version,
                   coverage, error_code, completed_at, created_at
              FROM review_runs
             WHERE type IN ('runtime', 'llm_package', 'llm_file', 'llm_summary',
                            'clamav', 'yara', 'dependency',
                            'archive_verify', 'egress_observation',
                            'decision_model', 'triage_small_llm', 'ocr_deep_review', 'pyright_typecheck')
          ORDER BY type, COALESCE(completed_at, created_at) DESC, id DESC
            """
        )
        return [_record(row) for row in rows]

    async def get_review_observability_snapshot(self, since: datetime) -> dict[str, Any]:
        pool = self._advanced_pool()
        queue_rows = await pool.fetch(
            """
            SELECT type, status, count(*)::bigint AS count
              FROM artifact_jobs
             WHERE status IN ('queued', 'running')
          GROUP BY type, status
          ORDER BY type, status
            """
        )
        stage_rows = await pool.fetch(
            """
            SELECT type,
                   count(*)::bigint AS sample_count,
                   count(*) FILTER (WHERE status = 'failed')::bigint AS failure_count,
                   count(*) FILTER (WHERE status = 'timed_out')::bigint AS timeout_count,
                   COALESCE(
                       avg(EXTRACT(EPOCH FROM (completed_at - started_at)) * 1000)
                           FILTER (WHERE started_at IS NOT NULL AND completed_at IS NOT NULL),
                       0
                   ) AS average_duration_ms,
                   COALESCE(
                       percentile_cont(0.95) WITHIN GROUP (
                           ORDER BY EXTRACT(EPOCH FROM (completed_at - started_at)) * 1000
                       ) FILTER (WHERE started_at IS NOT NULL AND completed_at IS NOT NULL),
                       0
                   ) AS p95_duration_ms
              FROM review_runs
             WHERE queued_at >= $1
          GROUP BY type
          ORDER BY type
            """,
            since,
        )
        manual_row = await pool.fetchrow(
            """
            SELECT count(*)::bigint AS waiting_count,
                   COALESCE(avg(EXTRACT(EPOCH FROM (
                       now() - COALESCE(automated_review_completed_at, updated_at, created_at)
                   ))), 0) AS average_wait_seconds,
                   COALESCE(max(EXTRACT(EPOCH FROM (
                       now() - COALESCE(automated_review_completed_at, updated_at, created_at)
                   ))), 0) AS max_wait_seconds
              FROM plugin_artifacts
             WHERE review_status = 'pending_review'
            """
        )
        routing_rows = await pool.fetch(
            """
            SELECT action, source, count(*)::bigint AS count
              FROM review_decisions
             WHERE created_at >= $1
          GROUP BY action, source
          ORDER BY action, source
            """,
            since,
        )
        revoke_rows = await pool.fetch(
            """
            SELECT status, count(*)::bigint AS count
              FROM artifact_jobs
             WHERE type = 'revoke'
               AND created_at >= $1
          GROUP BY status
          ORDER BY status
            """,
            since,
        )
        latest_rows = await pool.fetch(
            """
            SELECT DISTINCT ON (type)
                   type, status, tool_name, tool_version, ruleset_version,
                   coverage, error_code, completed_at, created_at
              FROM review_runs
             WHERE type IN ('runtime', 'llm_package', 'llm_file', 'llm_summary',
                            'clamav', 'yara', 'dependency',
                            'archive_verify', 'egress_observation',
                            'triage_small_llm', 'ocr_deep_review')
          ORDER BY type, COALESCE(completed_at, created_at) DESC, id DESC
            """
        )
        return {
            "window_started_at": since,
            "oldest_queued_at": await pool.fetchval(
                """SELECT min(queued_at) FROM external_review_requests
                    WHERE request_state='active' AND phase IN ('pending_dispatch', 'queued')"""
            ),
            "queue": [_record(row) for row in queue_rows],
            "stages": [_record(row) for row in stage_rows],
            "manual_wait": _record(manual_row),
            "routing": [_record(row) for row in routing_rows],
            "revoke": [_record(row) for row in revoke_rows],
            "latest_tool_runs": [_record(row) for row in latest_rows],
        }

    async def append_review_policy_event(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                row = await self._insert_review_policy_event(
                    connection,
                    str(payload["policy_id"]),
                    payload,
                )
        return _record(row)

    async def list_review_policy_events(self, policy_id: str) -> list[dict[str, Any]]:
        rows = await self._advanced_pool().fetch(
            """
            SELECT * FROM review_policy_events
             WHERE policy_id = $1
          ORDER BY created_at ASC, id ASC
            """,
            policy_id,
        )
        return [_record(row) for row in rows]

    async def transition_review_policy(
        self,
        policy_id: str,
        *,
        action: str,
        expected_policy_sha256: str,
        expected_active_policy_id: str | None,
        validation_summary: Mapping[str, Any] | None,
        event: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        normalized_action = ReviewPolicyEventAction(action)
        if str(event.get("action") or "") != normalized_action.value:
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
        pool = self._advanced_pool()
        try:
            async with pool.acquire() as connection:
                async with connection.transaction():
                    repeated = await connection.fetchrow(
                        """
                        SELECT * FROM review_policy_events
                         WHERE idempotency_key = $1
                         FOR UPDATE
                        """,
                        event["idempotency_key"],
                    )
                    if repeated:
                        self._validate_review_policy_event_identity(
                            repeated,
                            policy_id,
                            normalized_action.value,
                        )
                        row = await connection.fetchrow(
                            "SELECT * FROM review_policies WHERE id = $1",
                            policy_id,
                        )
                        return _record(row) if row else None

                    if normalized_action is ReviewPolicyEventAction.VALIDATE:
                        row = await self._validate_review_policy_record(
                            connection,
                            policy_id,
                            expected_policy_sha256,
                            validation_summary,
                        )
                    else:
                        row = await self._transition_review_policy_state(
                            connection,
                            policy_id,
                            action=normalized_action,
                            expected_policy_sha256=expected_policy_sha256,
                            expected_active_policy_id=expected_active_policy_id,
                            event=event,
                        )
                    if not row:
                        return None
                    policy_event = await self._insert_review_policy_event(
                        connection,
                        policy_id,
                        event,
                    )
                    await self._insert_review_policy_notification(
                        connection,
                        _record(row),
                        normalized_action,
                        _record(policy_event),
                    )
            return _record(row)
        except asyncpg.UniqueViolationError as exc:
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_ACTIVATION_CONFLICT.value) from exc

    async def _validate_review_policy_record(
        self,
        connection: ConnectionLike,
        policy_id: str,
        expected_policy_sha256: str,
        validation_summary: Mapping[str, Any] | None,
    ) -> asyncpg.Record | None:
        row = await connection.fetchrow(
            "SELECT * FROM review_policies WHERE id = $1 FOR UPDATE",
            policy_id,
        )
        if not row:
            return None
        self._validate_review_policy_sha(row, expected_policy_sha256)
        if str(row["status"]) not in {
            ReviewPolicyStatus.DRAFT.value,
            ReviewPolicyStatus.RETIRED.value,
        }:
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
        return await connection.fetchrow(
            """
            UPDATE review_policies
               SET validation_summary = $2::jsonb,
                   validated_at = now(),
                   updated_at = now()
             WHERE id = $1
         RETURNING *
            """,
            policy_id,
            dict(validation_summary or {}),
        )

    async def _transition_review_policy_state(
        self,
        connection: ConnectionLike,
        policy_id: str,
        *,
        action: ReviewPolicyEventAction,
        expected_policy_sha256: str,
        expected_active_policy_id: str | None,
        event: Mapping[str, Any],
    ) -> asyncpg.Record | None:
        if action not in {
            ReviewPolicyEventAction.ACTIVATE,
            ReviewPolicyEventAction.RETIRE,
            ReviewPolicyEventAction.ROLLBACK,
        }:
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)

        await connection.fetch(
            """
            SELECT id FROM review_policies
             WHERE is_default
          ORDER BY id
             FOR UPDATE
            """
        )
        row = await connection.fetchrow(
            "SELECT * FROM review_policies WHERE id = $1 FOR UPDATE",
            policy_id,
        )
        if not row:
            return None
        self._validate_review_policy_sha(row, expected_policy_sha256)
        if not bool(row["is_default"]):
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)

        active = await connection.fetchrow(
            """
            SELECT * FROM review_policies
             WHERE status = 'active' AND is_default
             FOR UPDATE
            """
        )
        active_id = str(active["id"]) if active else None
        if active_id != expected_active_policy_id:
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_ACTIVATION_CONFLICT.value)

        if action in {
            ReviewPolicyEventAction.ACTIVATE,
            ReviewPolicyEventAction.ROLLBACK,
        }:
            expected_status = (
                ReviewPolicyStatus.DRAFT
                if action is ReviewPolicyEventAction.ACTIVATE
                else ReviewPolicyStatus.RETIRED
            )
            if str(row["status"]) != expected_status.value or not _policy_validation_is_current(
                row
            ):
                raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
            if active and str(active["id"]) != policy_id:
                retired = await connection.fetchrow(
                    """
                    UPDATE review_policies
                       SET status = 'retired', retired_at = now(), updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    active["id"],
                )
                await self._insert_superseded_policy_event(
                    connection,
                    _record(_require_record(retired)),
                    target=row,
                    event=event,
                )
            return await connection.fetchrow(
                """
                UPDATE review_policies
                   SET status = 'active', activated_at = now(), retired_at = NULL,
                       updated_at = now()
                 WHERE id = $1
             RETURNING *
                """,
                policy_id,
            )

        if str(row["status"]) not in {
            ReviewPolicyStatus.DRAFT.value,
            ReviewPolicyStatus.ACTIVE.value,
        }:
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
        return await connection.fetchrow(
            """
            UPDATE review_policies
               SET status = 'retired', retired_at = now(), updated_at = now()
             WHERE id = $1
         RETURNING *
            """,
            policy_id,
        )

    async def _insert_superseded_policy_event(
        self,
        connection: ConnectionLike,
        retired: Mapping[str, Any],
        *,
        target: Mapping[str, Any],
        event: Mapping[str, Any],
    ) -> None:
        payload = {
            **dict(event),
            "action": ReviewPolicyEventAction.RETIRE.value,
            "base_version": str(retired["version"]),
            "diff": {
                "redacted": True,
                "superseded_by_policy_sha256": str(target["policy_sha256"]),
            },
            "idempotency_key": (f"{event['idempotency_key']}:retire:{str(retired['id'])}"),
        }
        await self._insert_review_policy_event(connection, str(retired["id"]), payload)

    async def _insert_review_policy_event(
        self,
        connection: ConnectionLike,
        policy_id: str,
        payload: Mapping[str, Any],
    ) -> asyncpg.Record:
        existing = await connection.fetchrow(
            """
            SELECT * FROM review_policy_events
             WHERE idempotency_key = $1
             FOR UPDATE
            """,
            payload["idempotency_key"],
        )
        if existing:
            self._validate_review_policy_event_identity(
                existing,
                policy_id,
                str(payload["action"]),
            )
            return existing
        return _require_record(
            await connection.fetchrow(
                """
            INSERT INTO review_policy_events (
                id, policy_id, action, actor_user_id, actor_nickname,
                reason, request_id, base_version, diff, idempotency_key
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10)
            RETURNING *
            """,
                payload.get("id") or new_domain_id("policy_event"),
                policy_id,
                payload["action"],
                payload.get("actor_user_id"),
                payload.get("actor_nickname", ""),
                payload.get("reason", ""),
                payload["request_id"],
                payload.get("base_version", ""),
                dict(payload.get("diff") or {}),
                payload["idempotency_key"],
            )
        )

    async def _insert_review_policy_notification(
        self,
        connection: ConnectionLike,
        policy: Mapping[str, Any],
        action: ReviewPolicyEventAction,
        event: Mapping[str, Any],
    ) -> None:
        event_type = {
            ReviewPolicyEventAction.ACTIVATE: "review_policy_activated",
            ReviewPolicyEventAction.RETIRE: "review_policy_retired",
            ReviewPolicyEventAction.ROLLBACK: "review_policy_rolled_back",
        }.get(action)
        if not event_type:
            return
        policy_id = str(policy["id"])
        policy_event_id = str(event["id"])
        await connection.execute(
            """
            INSERT INTO outbox_events (
                id, event_type, aggregate_type, aggregate_id,
                recipient_user_id, payload, dedupe_key
            )
            VALUES ($1, $2, 'review_policy', $3, NULL, $4::jsonb, $5)
            ON CONFLICT (dedupe_key) DO UPDATE
               SET dedupe_key = EXCLUDED.dedupe_key
            """,
            new_domain_id("outbox"),
            event_type,
            policy_id,
            {
                "policy_id": policy_id,
                "version": str(policy["version"]),
                "action": action.value,
                "status": str(policy["status"]),
                "reason": str(event.get("reason") or ""),
            },
            f"review-policy:{policy_id}:{policy_event_id}",
        )

    @staticmethod
    def _validate_review_policy_event_identity(
        event: Mapping[str, Any],
        policy_id: str,
        action: str,
    ) -> None:
        if str(event["policy_id"]) != policy_id or str(event["action"]) != action:
            raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)

    @staticmethod
    def _validate_review_policy_sha(
        policy: Mapping[str, Any],
        expected_policy_sha256: str,
    ) -> None:
        if str(policy["policy_sha256"]) != expected_policy_sha256:
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_VERSION_CONFLICT.value)

    async def bind_artifact_policy(
        self,
        artifact_id: str,
        policy_id: str,
        *,
        review_mode: str | None = None,
    ) -> dict[str, Any] | None:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    UPDATE plugin_artifacts
                       SET policy_version_id = $2,
                           review_coverage = CASE
                               WHEN $3::text IS NULL
                                   OR COALESCE(review_coverage, '{}'::jsonb) ? 'review_mode'
                               THEN COALESCE(review_coverage, '{}'::jsonb)
                               ELSE COALESCE(review_coverage, '{}'::jsonb)
                                   || jsonb_build_object('review_mode', $3::text)
                           END,
                           updated_at = now()
                     WHERE id = $1
                       AND (policy_version_id IS NULL OR policy_version_id = $2)
                 RETURNING *
                    """,
                    artifact_id,
                    policy_id,
                    review_mode,
                )
                if row:
                    return _record(row)
                current = await connection.fetchrow(
                    "SELECT * FROM plugin_artifacts WHERE id = $1",
                    artifact_id,
                )
                if not current:
                    return None
                raise ValueError(ArtifactErrorCode.ARTIFACT_POLICY_SNAPSHOT_CONFLICT.value)

    async def snapshot_active_review_policy(
        self,
        artifact_id: str,
    ) -> dict[str, Any] | None:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                artifact = await connection.fetchrow(
                    "SELECT * FROM plugin_artifacts WHERE id = $1 FOR UPDATE",
                    artifact_id,
                )
                if not artifact:
                    return None
                if artifact["policy_version_id"] is not None:
                    return _record(artifact)
                if str(artifact["review_status"]) not in {
                    ReviewStatus.QUARANTINED.value,
                    ReviewStatus.PRECHECKING.value,
                    ReviewStatus.PROCESSING_FAILED.value,
                }:
                    raise ValueError(ArtifactErrorCode.ARTIFACT_POLICY_SNAPSHOT_CONFLICT.value)

                await connection.fetch(
                    """
                    SELECT id FROM review_policies
                     WHERE is_default
                  ORDER BY id
                     FOR SHARE
                    """
                )
                policy = await connection.fetchrow(
                    """
                    SELECT * FROM review_policies
                     WHERE status = 'active' AND is_default
                    """
                )
                if not policy or not _policy_validation_is_current(policy):
                    return _record(artifact)
                artifact = await connection.fetchrow(
                    """
                    UPDATE plugin_artifacts
                       SET policy_version_id = $2, updated_at = now()
                     WHERE id = $1
                       AND policy_version_id IS NULL
                 RETURNING *
                    """,
                    artifact_id,
                    policy["id"],
                )
        return _record(artifact)

    async def migrate_artifact_policy(
        self,
        artifact_id: str,
        target_policy_id: str,
        *,
        actor: Mapping[str, Any],
        reason: str,
        request_id: str,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                existing = await connection.fetchrow(
                    "SELECT * FROM review_decisions WHERE idempotency_key = $1 FOR UPDATE",
                    idempotency_key,
                )
                if existing:
                    if (
                        str(existing["artifact_id"]) != artifact_id
                        or str(existing["action"]) != DecisionAction.POLICY_MIGRATE.value
                        or str(existing["policy_version_id"] or "") != target_policy_id
                    ):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    artifact = await connection.fetchrow(
                        "SELECT * FROM plugin_artifacts WHERE id = $1",
                        artifact_id,
                    )
                    return _record(artifact) if artifact else None

                artifact = await connection.fetchrow(
                    "SELECT * FROM plugin_artifacts WHERE id = $1 FOR UPDATE",
                    artifact_id,
                )
                if not artifact:
                    return None
                if ReviewStatus(str(artifact["review_status"])) in TERMINAL_REVIEW_STATUSES:
                    raise ValueError(ArtifactErrorCode.ARTIFACT_POLICY_MIGRATION_FORBIDDEN.value)

                await connection.fetch(
                    """
                    SELECT id FROM review_policies
                     WHERE is_default
                  ORDER BY id
                     FOR SHARE
                    """
                )
                target = await connection.fetchrow(
                    "SELECT * FROM review_policies WHERE id = $1",
                    target_policy_id,
                )
                if (
                    not target
                    or str(target["status"]) != ReviewPolicyStatus.ACTIVE.value
                    or not _policy_validation_is_current(target)
                ):
                    raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)

                previous_policy_id = str(artifact["policy_version_id"] or "")
                if previous_policy_id == target_policy_id:
                    raise ValueError(ArtifactErrorCode.ARTIFACT_POLICY_SNAPSHOT_CONFLICT.value)
                previous = (
                    await connection.fetchrow(
                        "SELECT * FROM review_policies WHERE id = $1",
                        previous_policy_id,
                    )
                    if previous_policy_id
                    else None
                )
                migration = {
                    "from_policy_version_id": previous_policy_id or None,
                    "from_policy_sha256": str(previous["policy_sha256"]) if previous else "",
                    "to_policy_version_id": target_policy_id,
                    "to_policy_sha256": str(target["policy_sha256"]),
                    "invalidates_automated_review": True,
                    "request_id": request_id,
                }
                await connection.execute(
                    """
                    UPDATE external_review_requests
                       SET request_state = 'cancelled',
                           phase = 'cancelled',
                           terminal_status = 'cancelled',
                           terminal_reason = 'policy_migrated',
                           finished_at = now(),
                           next_reconcile_at = NULL,
                           updated_at = now()
                     WHERE artifact_id = $1
                       AND request_state = 'active'
                    """,
                    artifact_id,
                )
                await connection.execute(
                    """
                    UPDATE artifact_jobs
                       SET status = 'cancelled',
                           lease_owner = NULL,
                           lease_expires_at = NULL,
                           completed_at = now(),
                           updated_at = now()
                     WHERE artifact_id = $1
                       AND type = ANY($2::text[])
                       AND status IN ('queued', 'running')
                       AND stage_name IS DISTINCT FROM 'runtime:shadow'
                    """,
                    artifact_id,
                    list(REVIEW_JOB_TYPES),
                )
                await connection.execute(
                    """
                    INSERT INTO review_decisions (
                        id, artifact_id, action, from_status, to_status, reason,
                        reviewer_user_id, reviewer_nickname, policy_version,
                        idempotency_key, source, policy_version_id, metadata
                    )
                    VALUES (
                        $1, $2, 'policy_migrate', $3, $3, $4, $5, $6,
                        $7, $8, 'admin', $9, $10::jsonb
                    )
                    """,
                    new_domain_id("decision"),
                    artifact_id,
                    artifact["review_status"],
                    reason,
                    actor.get("id"),
                    _actor_name(actor),
                    target["version"],
                    idempotency_key,
                    target_policy_id,
                    {"policy_migration": migration},
                )
                artifact = await connection.fetchrow(
                    """
                    UPDATE plugin_artifacts
                       SET policy_version_id = $2,
                           review_coverage = review_coverage
                               || jsonb_build_object('policy_migration', $3::jsonb),
                           automated_review_completed_at = NULL,
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    artifact_id,
                    target_policy_id,
                    migration,
                )
        return _record(artifact)

    async def update_artifact_review_coverage(
        self,
        artifact_id: str,
        coverage: Mapping[str, Any],
        *,
        automated_review_completed: bool = False,
    ) -> dict[str, Any] | None:
        row = await self._advanced_pool().fetchrow(
            """
            UPDATE plugin_artifacts
               SET review_coverage = CASE
                    WHEN review_coverage ? 'review_mode' AND NOT ($2::jsonb ? 'review_mode')
                    THEN jsonb_set($2::jsonb, '{review_mode}', review_coverage->'review_mode')
                    ELSE $2::jsonb
                   END,
                   automated_review_completed_at = CASE
                       WHEN $3 THEN now()
                       ELSE automated_review_completed_at
                   END,
                   updated_at = now()
             WHERE id = $1
               AND NOT (review_coverage ? 'manual_approval')
         RETURNING *
            """,
            artifact_id,
            dict(coverage),
            automated_review_completed,
        )
        return _record(row) if row else None

    async def replace_artifact_diffs(
        self,
        artifact_id: str,
        base_artifact_id: str | None,
        *,
        current_tree_sha256: str,
        base_tree_sha256: str | None,
        diffs: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                await self._validate_diff_trees(
                    connection,
                    artifact_id,
                    base_artifact_id,
                    current_tree_sha256,
                    base_tree_sha256,
                )
                await connection.execute(
                    "DELETE FROM artifact_file_diffs WHERE artifact_id = $1",
                    artifact_id,
                )
                records = [
                    (
                        str(item.get("id") or new_domain_id("diff")),
                        artifact_id,
                        base_artifact_id,
                        item.get("base_file_id"),
                        item.get("current_file_id"),
                        item["path"],
                        item.get("base_path", ""),
                        item["change_type"],
                        item.get("base_sha256"),
                        item.get("current_sha256"),
                        base_tree_sha256,
                        current_tree_sha256,
                        item.get("hunks_key"),
                        dict(item.get("stats") or {}),
                    )
                    for item in diffs
                ]
                if records:
                    await connection.executemany(
                        """
                        INSERT INTO artifact_file_diffs (
                            id, artifact_id, base_artifact_id, base_file_id,
                            current_file_id, path, base_path, change_type,
                            base_sha256, current_sha256, base_tree_sha256,
                            current_tree_sha256, hunks_key, stats
                        )
                        VALUES (
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                            $11, $12, $13, $14::jsonb
                        )
                        """,
                        records,
                    )
                rows = await connection.fetch(
                    """
                    SELECT * FROM artifact_file_diffs
                     WHERE artifact_id = $1
                  ORDER BY path
                    """,
                    artifact_id,
                )
        return [_record(row) for row in rows]

    async def list_artifact_diffs(self, artifact_id: str) -> list[dict[str, Any]]:
        rows = await self._advanced_pool().fetch(
            """
            SELECT d.*,
                   base_file.path AS resolved_base_path,
                   current_file.path AS resolved_current_path
              FROM artifact_file_diffs d
         LEFT JOIN artifact_files base_file ON base_file.id = d.base_file_id
         LEFT JOIN artifact_files current_file ON current_file.id = d.current_file_id
             WHERE d.artifact_id = $1
          ORDER BY d.path
            """,
            artifact_id,
        )
        return [_record(row) for row in rows]

    async def get_artifact_diff(self, artifact_id: str, diff_id: str) -> dict[str, Any] | None:
        row = await self._advanced_pool().fetchrow(
            """
            SELECT d.*,
                   base_file.path AS resolved_base_path,
                   current_file.path AS resolved_current_path
              FROM artifact_file_diffs d
         LEFT JOIN artifact_files base_file ON base_file.id = d.base_file_id
         LEFT JOIN artifact_files current_file ON current_file.id = d.current_file_id
             WHERE d.artifact_id = $1
               AND d.id = $2
            """,
            artifact_id,
            diff_id,
        )
        return _record(row) if row else None

    async def replace_dependency_edges(
        self,
        artifact_id: str,
        *,
        tree_sha256: str,
        edges: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                artifact = await connection.fetchrow(
                    "SELECT tree_sha256 FROM plugin_artifacts WHERE id = $1 FOR UPDATE",
                    artifact_id,
                )
                if not artifact:
                    return []
                if str(artifact["tree_sha256"]) != tree_sha256:
                    raise ValueError(ArtifactErrorCode.DIFF_TREE_CHANGED.value)
                await connection.execute(
                    "DELETE FROM artifact_dependency_edges WHERE artifact_id = $1",
                    artifact_id,
                )
                records = [
                    (
                        str(item.get("id") or new_domain_id("edge")),
                        artifact_id,
                        item["source_file_id"],
                        item.get("target_file_id"),
                        item.get("target_name", ""),
                        item["edge_type"],
                        item.get("confidence", 1),
                        item.get("line_start"),
                        dict(item.get("metadata") or {}),
                    )
                    for item in edges
                ]
                if records:
                    await connection.executemany(
                        """
                        INSERT INTO artifact_dependency_edges (
                            id, artifact_id, source_file_id, target_file_id,
                            target_name, edge_type, confidence, line_start, metadata
                        )
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb)
                        """,
                        records,
                    )
                rows = await connection.fetch(
                    """
                    SELECT * FROM artifact_dependency_edges
                     WHERE artifact_id = $1
                  ORDER BY source_file_id, line_start NULLS FIRST, id
                    """,
                    artifact_id,
                )
        return [_record(row) for row in rows]

    async def list_dependency_edges(self, artifact_id: str) -> list[dict[str, Any]]:
        rows = await self._advanced_pool().fetch(
            """
            SELECT edge.*,
                   source.path AS source_path,
                   target.path AS target_path
              FROM artifact_dependency_edges edge
              JOIN artifact_files source ON source.id = edge.source_file_id
         LEFT JOIN artifact_files target ON target.id = edge.target_file_id
             WHERE edge.artifact_id = $1
          ORDER BY source.path, edge.line_start NULLS FIRST, edge.id
            """,
            artifact_id,
        )
        return [_record(row) for row in rows]

    async def replace_artifact_graph(
        self,
        artifact_id: str,
        *,
        tree_sha256: str,
        files: Sequence[Mapping[str, Any]],
        edges: Sequence[Mapping[str, Any]],
        coverage: Mapping[str, Any],
        base_artifact_id: str | None = None,
        base_tree_sha256: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                artifact = await connection.fetchrow(
                    """
                    SELECT plugin_id, tree_sha256, base_artifact_id
                      FROM plugin_artifacts
                     WHERE id = $1
                     FOR UPDATE
                    """,
                    artifact_id,
                )
                if not artifact:
                    return [], []
                if str(artifact["tree_sha256"]) != tree_sha256:
                    raise ValueError(ArtifactErrorCode.DIFF_TREE_CHANGED.value)
                if base_artifact_id is None:
                    if base_tree_sha256 is not None:
                        raise ValueError(ArtifactErrorCode.DIFF_BASE_INVALID.value)
                else:
                    declared_base_id = str(artifact["base_artifact_id"] or "") or None
                    if base_artifact_id == artifact_id or base_artifact_id != declared_base_id:
                        raise ValueError(ArtifactErrorCode.DIFF_BASE_INVALID.value)
                    base = await connection.fetchrow(
                        """
                        SELECT plugin_id, tree_sha256
                          FROM plugin_artifacts
                         WHERE id = $1
                         FOR SHARE
                        """,
                        base_artifact_id,
                    )
                    if (
                        base is None
                        or str(base["plugin_id"]) != str(artifact["plugin_id"])
                        or str(base["tree_sha256"]) != str(base_tree_sha256 or "")
                    ):
                        raise ValueError(ArtifactErrorCode.DIFF_BASE_INVALID.value)
                registered_file_ids = {
                    str(row["id"])
                    for row in await connection.fetch(
                        "SELECT id FROM artifact_files WHERE artifact_id = $1 FOR UPDATE",
                        artifact_id,
                    )
                }
                _validate_graph_projection(files, edges, registered_file_ids)
                updated_files: list[dict[str, Any]] = []
                for item in files:
                    row = await connection.fetchrow(
                        """
                        UPDATE artifact_files
                           SET is_entrypoint = $3,
                               is_reachable = $4,
                               graph_status = $5,
                               scan_summary = $6::jsonb
                         WHERE id = $1
                           AND artifact_id = $2
                     RETURNING *
                        """,
                        item["file_id"],
                        artifact_id,
                        bool(item.get("is_entrypoint")),
                        bool(item.get("is_reachable")),
                        str(item.get("graph_status") or "not_analyzed"),
                        dict(item.get("scan_summary") or {}),
                    )
                    if row is None:
                        raise ValueError(ArtifactErrorCode.IMPORT_GRAPH_INCOMPLETE.value)
                    updated_files.append(_record(row))
                await connection.execute(
                    "DELETE FROM artifact_dependency_edges WHERE artifact_id = $1",
                    artifact_id,
                )
                edge_records = [
                    (
                        str(item.get("id") or new_domain_id("edge")),
                        artifact_id,
                        item["source_file_id"],
                        item.get("target_file_id"),
                        item.get("target_name", ""),
                        item["edge_type"],
                        item.get("confidence", 1),
                        item.get("line_start"),
                        dict(item.get("metadata") or {}),
                    )
                    for item in edges
                ]
                if edge_records:
                    await connection.executemany(
                        """
                        INSERT INTO artifact_dependency_edges (
                            id, artifact_id, source_file_id, target_file_id,
                            target_name, edge_type, confidence, line_start, metadata
                        )
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb)
                        """,
                        edge_records,
                    )
                saved_edges = await connection.fetch(
                    """
                    SELECT * FROM artifact_dependency_edges
                     WHERE artifact_id = $1
                  ORDER BY source_file_id, line_start NULLS FIRST, id
                    """,
                    artifact_id,
                )
                await connection.execute(
                    """
                    UPDATE plugin_artifacts
                       SET review_coverage = review_coverage
                           || jsonb_build_object('import_graph', $2::jsonb),
                           updated_at = now()
                     WHERE id = $1
                    """,
                    artifact_id,
                    dict(coverage),
                )
        updated_files.sort(key=lambda item: str(item.get("path") or ""))
        return updated_files, [_record(row) for row in saved_edges]

    async def create_runtime_dispatch(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        row = await self._advanced_pool().fetchrow(
            """
            WITH candidate AS (
                SELECT id FROM plugin_artifacts
                 WHERE id=$2 AND review_status <> 'withdrawn' AND (
                     review_status <> 'approved' OR EXISTS (
                         SELECT 1 FROM review_runs r WHERE r.id=$3 AND r.artifact_id=$2
                            AND r.tool_name='runtime-shadow' AND r.status='running'
                     )
                 ) FOR SHARE
            )
            INSERT INTO runtime_dispatches (
                id, artifact_id, run_id, status, request, request_sha256,
                result_key, result_sha256, runner_id, image_digest,
                attempts, max_attempts, error_code, error_message
            )
            SELECT $1, $2, $3, $4, $5::jsonb, $6, $7, $8, $9, $10,
                   $11, $12, $13, $14 FROM candidate
            ON CONFLICT (run_id) WHERE status <> 'cancelled'
            DO UPDATE SET run_id = EXCLUDED.run_id
            RETURNING *
            """,
            payload.get("id") or new_domain_id("dispatch"),
            payload["artifact_id"],
            payload["run_id"],
            payload.get("status", RuntimeDispatchStatus.QUEUED.value),
            dict(payload.get("request") or {}),
            payload["request_sha256"],
            payload.get("result_key"),
            payload.get("result_sha256"),
            payload.get("runner_id", ""),
            payload.get("image_digest", ""),
            int(payload.get("attempts") or 0),
            int(payload.get("max_attempts") or 3),
            payload.get("error_code", ""),
            payload.get("error_message", ""),
        )
        if row is None:
            raise ValueError("review_already_approved")
        saved = _record(row)
        if (
            str(saved["artifact_id"]) != str(payload["artifact_id"])
            or str(saved["run_id"]) != str(payload["run_id"])
            or str(saved["request_sha256"]) != str(payload["request_sha256"])
        ):
            raise ValueError(ArtifactErrorCode.RUNTIME_DISPATCH_CONFLICT.value)
        return saved

    async def get_runtime_dispatch(self, dispatch_id: str) -> dict[str, Any] | None:
        row = await self._advanced_pool().fetchrow(
            "SELECT * FROM runtime_dispatches WHERE id = $1",
            dispatch_id,
        )
        return _record(row) if row else None

    async def claim_runtime_dispatches(
        self,
        runner_id: str,
        limit: int,
        lease_seconds: int,
    ) -> list[dict[str, Any]]:
        rows = await self._advanced_pool().fetch(
            """
            WITH candidates AS (
                SELECT id
                  FROM runtime_dispatches
                 WHERE attempts < max_attempts
                   AND (
                       status = 'queued'
                       OR (status = 'running' AND lease_expires_at < now())
                   )
              ORDER BY queued_at, id
                 FOR UPDATE SKIP LOCKED
                 LIMIT $2
            )
            UPDATE runtime_dispatches dispatch
               SET status = 'running',
                   attempts = dispatch.attempts + 1,
                   runner_id = $1,
                   lease_owner = $1,
                   lease_expires_at = now() + ($3 * interval '1 second'),
                   started_at = COALESCE(dispatch.started_at, now()),
                   updated_at = now()
              FROM candidates
             WHERE dispatch.id = candidates.id
         RETURNING dispatch.*
            """,
            runner_id,
            limit,
            lease_seconds,
        )
        return [_record(row) for row in rows]

    async def renew_runtime_dispatch_lease(
        self,
        dispatch_id: str,
        runner_id: str,
        lease_seconds: int,
    ) -> bool:
        result = await self._advanced_pool().execute(
            """
            UPDATE runtime_dispatches
               SET lease_expires_at = now() + ($3 * interval '1 second'),
                   updated_at = now()
             WHERE id = $1
               AND status = 'running'
               AND lease_owner = $2
            """,
            dispatch_id,
            runner_id,
            lease_seconds,
        )
        return result.endswith(" 1")

    async def complete_runtime_dispatch(
        self,
        dispatch_id: str,
        runner_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        status = _validate_runtime_completion_payload(payload)
        row = await self._advanced_pool().fetchrow(
            """
            UPDATE runtime_dispatches
               SET status = $3,
                   result_key = $4,
                   result_sha256 = $5,
                   image_digest = COALESCE(NULLIF($6, ''), image_digest),
                   error_code = $7,
                   error_message = $8,
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   completed_at = now(),
                   updated_at = now()
             WHERE id = $1
               AND status = 'running'
               AND lease_owner = $2
         RETURNING *
            """,
            dispatch_id,
            runner_id,
            status.value,
            payload.get("result_key"),
            payload.get("result_sha256"),
            payload.get("image_digest", ""),
            payload.get("error_code", ""),
            payload.get("error_message", ""),
        )
        return _record(row) if row else None

    async def expire_runtime_dispatches(self, limit: int) -> list[dict[str, Any]]:
        rows = await self._advanced_pool().fetch(
            """
            WITH candidates AS (
                SELECT id
                  FROM runtime_dispatches
                 WHERE status = 'running'
                   AND attempts >= max_attempts
                   AND lease_expires_at < now()
              ORDER BY lease_expires_at, id
                 FOR UPDATE SKIP LOCKED
                 LIMIT $1
            )
            UPDATE runtime_dispatches dispatch
               SET status = 'timed_out',
                   error_code = 'runtime_dispatch_timeout',
                   error_message = 'Runtime runner exhausted all lease attempts',
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   completed_at = now(),
                   updated_at = now()
              FROM candidates
             WHERE dispatch.id = candidates.id
         RETURNING dispatch.*
            """,
            limit,
        )
        return [_record(row) for row in rows]

    async def cancel_runtime_dispatch(
        self,
        dispatch_id: str,
        *,
        error_code: str,
        error_message: str,
    ) -> dict[str, Any] | None:
        row = await self._advanced_pool().fetchrow(
            """
            UPDATE runtime_dispatches
               SET status = 'cancelled',
                   error_code = $2,
                   error_message = $3,
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   completed_at = now(),
                   updated_at = now()
             WHERE id = $1
               AND status IN ('queued', 'running')
         RETURNING *
            """,
            dispatch_id,
            error_code,
            error_message,
        )
        return _record(row) if row else None

    async def collect_runtime_dispatch(
        self,
        dispatch_id: str,
        run_payload: Mapping[str, Any] | None = None,
        findings: Sequence[Mapping[str, Any]] = (),
        sbom_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                dispatch = await connection.fetchrow(
                    """
                    SELECT * FROM runtime_dispatches
                     WHERE id = $1
                       AND collected_at IS NULL
                       AND status IN ('succeeded', 'failed', 'timed_out', 'cancelled')
                     FOR UPDATE
                    """,
                    dispatch_id,
                )
                if not dispatch:
                    return None
                if run_payload is not None:
                    status = str(run_payload["status"])
                    if status not in {"succeeded", "failed", "timed_out", "cancelled"}:
                        raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
                    run = await connection.fetchrow(
                        """
                        UPDATE review_runs
                           SET status = $2,
                               summary = $3,
                               raw_result = $4::jsonb,
                               raw_result_key = $5,
                               error_code = $6,
                               output_sha256 = COALESCE(NULLIF($7, ''), output_sha256),
                               coverage = $8::jsonb,
                               container_image_digest = COALESCE(
                                   NULLIF($9, ''), container_image_digest
                               ),
                               dependency_snapshot_sha256 = COALESCE(
                                   NULLIF($10, ''), dependency_snapshot_sha256
                               ),
                               worker_id = COALESCE(NULLIF($11, ''), worker_id),
                               completed_at = now()
                         WHERE id = $1
                           AND type = 'runtime'
                           AND status IN ('queued', 'running')
                     RETURNING *
                        """,
                        dispatch["run_id"],
                        status,
                        run_payload.get("summary", ""),
                        dict(run_payload.get("raw_result") or {}),
                        run_payload.get("raw_result_key"),
                        run_payload.get("error_code", ""),
                        run_payload.get("output_sha256", ""),
                        dict(run_payload.get("coverage") or {}),
                        run_payload.get("container_image_digest", ""),
                        run_payload.get("dependency_snapshot_sha256", ""),
                        run_payload.get("worker_id", ""),
                    )
                    if not run:
                        raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
                    for finding in findings:
                        await _upsert_runtime_finding(
                            connection,
                            str(dispatch["artifact_id"]),
                            str(dispatch["run_id"]),
                            finding,
                        )
                    if sbom_payload is not None:
                        if str(sbom_payload.get("artifact_id") or "") != str(
                            dispatch["artifact_id"]
                        ) or str(sbom_payload.get("run_id") or "") != str(dispatch["run_id"]):
                            raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
                        saved_sbom = await connection.fetchrow(
                            """
                            INSERT INTO artifact_sboms (
                                id, artifact_id, run_id, format, document_sha256,
                                object_key, package_count, generator, tool_version
                            )
                            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                            ON CONFLICT (artifact_id, run_id, format, document_sha256)
                            DO UPDATE SET document_sha256 = EXCLUDED.document_sha256
                              WHERE artifact_sboms.object_key = EXCLUDED.object_key
                            RETURNING object_key
                            """,
                            sbom_payload.get("id") or new_domain_id("sbom"),
                            sbom_payload["artifact_id"],
                            sbom_payload["run_id"],
                            sbom_payload["format"],
                            sbom_payload["document_sha256"],
                            sbom_payload["object_key"],
                            int(sbom_payload.get("package_count") or 0),
                            sbom_payload["generator"],
                            sbom_payload.get("tool_version", ""),
                        )
                        if not saved_sbom:
                            raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
                row = await connection.fetchrow(
                    """
                    UPDATE runtime_dispatches
                       SET collected_at = now(),
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    dispatch_id,
                )
        return _record(row)

    async def create_review_comment(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                    payload["idempotency_key"],
                )
                existing = await connection.fetchrow(
                    "SELECT * FROM review_comments WHERE idempotency_key = $1",
                    payload["idempotency_key"],
                )
                if existing:
                    create_event = await connection.fetchrow(
                        """
                        SELECT * FROM review_comment_events
                         WHERE thread_id = $1 AND type = 'create'
                      ORDER BY created_at, id
                         LIMIT 1
                        """,
                        existing["id"],
                    )
                    if not _same_comment_creation(existing, create_event, payload):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    return _record(existing)
                artifact = await connection.fetchrow(
                    "SELECT review_status FROM plugin_artifacts WHERE id = $1 FOR UPDATE",
                    payload["artifact_id"],
                )
                if not artifact:
                    raise ValueError(ArtifactErrorCode.COMMENT_LINE_INVALID.value)
                if ReviewStatus(str(artifact["review_status"])) in TERMINAL_REVIEW_STATUSES:
                    raise ValueError(ArtifactErrorCode.COMMENT_THREAD_LOCKED.value)
                thread_id = str(payload.get("id") or new_domain_id("comment"))
                row = await connection.fetchrow(
                    """
                    INSERT INTO review_comments (
                        id, artifact_id, source_thread_id, file_id, file_path,
                        file_sha256, side, line_start, line_end, body,
                        reviewer_user_id, reviewer_nickname, reviewer_role,
                        idempotency_key
                    )
                    VALUES (
                        $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                        $11, $12, $13, $14
                    )
                    RETURNING *
                    """,
                    thread_id,
                    payload["artifact_id"],
                    payload.get("source_thread_id"),
                    payload.get("file_id"),
                    payload["file_path"],
                    payload["file_sha256"],
                    payload["side"],
                    int(payload["line_start"]),
                    int(payload["line_end"]),
                    payload["body"],
                    payload.get("reviewer_user_id"),
                    payload.get("reviewer_nickname", ""),
                    payload["reviewer_role"],
                    payload["idempotency_key"],
                )
                await connection.execute(
                    """
                    INSERT INTO review_comment_events (
                        id, thread_id, artifact_id, type, body, actor_user_id,
                        actor_nickname, actor_role, expected_version,
                        resulting_version, metadata, idempotency_key
                    )
                    VALUES (
                        $1, $2, $3, 'create', $4, $5, $6, $7, 0, 1,
                        $8::jsonb, $9
                    )
                    """,
                    new_domain_id("comment_event"),
                    thread_id,
                    payload["artifact_id"],
                    payload["body"],
                    payload.get("reviewer_user_id"),
                    payload.get("reviewer_nickname", ""),
                    payload["reviewer_role"],
                    dict(payload.get("metadata") or {}),
                    payload.get("event_idempotency_key") or f"{payload['idempotency_key']}:create",
                )
        return _record(row)

    async def append_review_comment_event(
        self,
        thread_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        event_type = ReviewCommentEventType(str(payload["type"]))
        if event_type is ReviewCommentEventType.CREATE:
            raise ValueError(ArtifactErrorCode.COMMENT_VERSION_CONFLICT.value)
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                    payload["idempotency_key"],
                )
                existing_event = await connection.fetchrow(
                    "SELECT * FROM review_comment_events WHERE idempotency_key = $1",
                    payload["idempotency_key"],
                )
                if existing_event:
                    if not _same_comment_event(existing_event, thread_id, payload):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    existing_thread = await connection.fetchrow(
                        "SELECT * FROM review_comments WHERE id = $1",
                        thread_id,
                    )
                    return _record(existing_thread) if existing_thread else None
                thread_identity = await connection.fetchrow(
                    "SELECT artifact_id FROM review_comments WHERE id = $1",
                    thread_id,
                )
                if not thread_identity:
                    return None
                artifact = await connection.fetchrow(
                    "SELECT review_status FROM plugin_artifacts WHERE id = $1 FOR UPDATE",
                    thread_identity["artifact_id"],
                )
                thread = await connection.fetchrow(
                    "SELECT * FROM review_comments WHERE id = $1 FOR UPDATE",
                    thread_id,
                )
                if not artifact or not thread:
                    return None
                if (
                    ReviewStatus(str(artifact["review_status"])) in TERMINAL_REVIEW_STATUSES
                    or thread["locked_at"] is not None
                ):
                    raise ValueError(ArtifactErrorCode.COMMENT_THREAD_LOCKED.value)
                expected_version = int(payload["expected_version"])
                if int(thread["version"]) != expected_version:
                    raise ValueError(ArtifactErrorCode.COMMENT_VERSION_CONFLICT.value)
                resulting_version = expected_version + 1
                row = await connection.fetchrow(
                    """
                    UPDATE review_comments
                       SET body = CASE WHEN $2 = 'edit' THEN $3 ELSE body END,
                           resolved = CASE
                               WHEN $2 = 'resolve' THEN true
                               WHEN $2 = 'reopen' THEN false
                               ELSE resolved
                           END,
                           resolved_by_user_id = CASE
                               WHEN $2 = 'resolve' THEN $4
                               WHEN $2 = 'reopen' THEN NULL
                               ELSE resolved_by_user_id
                           END,
                           resolved_by_nickname = CASE
                               WHEN $2 = 'resolve' THEN $5
                               WHEN $2 = 'reopen' THEN ''
                               ELSE resolved_by_nickname
                           END,
                           resolved_at = CASE
                               WHEN $2 = 'resolve' THEN now()
                               WHEN $2 = 'reopen' THEN NULL
                               ELSE resolved_at
                           END,
                           version = $6,
                           updated_at = now()
                     WHERE id = $1
                 RETURNING *
                    """,
                    thread_id,
                    event_type.value,
                    payload.get("body", ""),
                    payload.get("actor_user_id"),
                    payload.get("actor_nickname", ""),
                    resulting_version,
                )
                await connection.execute(
                    """
                    INSERT INTO review_comment_events (
                        id, thread_id, artifact_id, type, body, actor_user_id,
                        actor_nickname, actor_role, expected_version,
                        resulting_version, metadata, idempotency_key
                    )
                    VALUES (
                        $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                        $11::jsonb, $12
                    )
                    """,
                    payload.get("id") or new_domain_id("comment_event"),
                    thread_id,
                    thread["artifact_id"],
                    event_type.value,
                    payload.get("body", ""),
                    payload.get("actor_user_id"),
                    payload.get("actor_nickname", ""),
                    payload["actor_role"],
                    expected_version,
                    resulting_version,
                    dict(payload.get("metadata") or {}),
                    payload["idempotency_key"],
                )
        return _record(row)

    async def get_review_comment(
        self,
        artifact_id: str,
        thread_id: str,
        *,
        event_limit: int = 20,
    ) -> dict[str, Any] | None:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            thread = await connection.fetchrow(
                "SELECT * FROM review_comments WHERE artifact_id = $1 AND id = $2",
                artifact_id,
                thread_id,
            )
            if not thread:
                return None
            events = await connection.fetch(
                """
                SELECT * FROM review_comment_events
                 WHERE artifact_id = $1 AND thread_id = $2
              ORDER BY created_at DESC, id DESC
                 LIMIT $3
                """,
                artifact_id,
                thread_id,
                event_limit,
            )
            event_count = await connection.fetchval(
                """
                SELECT count(*) FROM review_comment_events
                 WHERE artifact_id = $1 AND thread_id = $2
                """,
                artifact_id,
                thread_id,
            )
        selected = [_record(event) for event in reversed(events)]
        return {
            **_record(thread),
            "events": selected,
            "event_count": int(event_count or 0),
            "events_truncated": int(event_count or 0) > len(selected),
        }

    async def list_review_comments(
        self,
        artifact_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
        event_limit: int = 20,
    ) -> list[dict[str, Any]]:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            threads = await connection.fetch(
                """
                SELECT * FROM review_comments
                 WHERE artifact_id = $1
              ORDER BY file_path, line_start, created_at, id
                 LIMIT $2 OFFSET $3
                """,
                artifact_id,
                limit,
                offset,
            )
            thread_ids = [str(thread["id"]) for thread in threads]
            if not thread_ids:
                return []
            events = await connection.fetch(
                """
                SELECT selected.*
                  FROM unnest($2::text[]) AS target(thread_id)
            CROSS JOIN LATERAL (
                        SELECT * FROM review_comment_events event
                         WHERE event.artifact_id = $1
                           AND event.thread_id = target.thread_id
                      ORDER BY event.created_at DESC, event.id DESC
                         LIMIT $3
                    ) AS selected
                """,
                artifact_id,
                thread_ids,
                event_limit,
            )
            counts = await connection.fetch(
                """
                SELECT thread_id, count(*) AS total
                  FROM review_comment_events
                 WHERE artifact_id = $1
                   AND thread_id = ANY($2::text[])
              GROUP BY thread_id
                """,
                artifact_id,
                thread_ids,
            )
        grouped: dict[str, list[dict[str, Any]]] = {}
        for event in events:
            grouped.setdefault(str(event["thread_id"]), []).append(_record(event))
        event_counts = {str(item["thread_id"]): int(item["total"]) for item in counts}
        for values in grouped.values():
            values.sort(key=lambda item: (item["created_at"], item["id"]))
        return [
            {
                **_record(thread),
                "events": grouped.get(str(thread["id"]), []),
                "event_count": event_counts.get(str(thread["id"]), 0),
                "events_truncated": event_counts.get(str(thread["id"]), 0)
                > len(grouped.get(str(thread["id"]), [])),
            }
            for thread in threads
        ]

    async def count_review_comments(self, artifact_id: str) -> int:
        value = await self._advanced_pool().fetchrow(
            "SELECT count(*) AS total FROM review_comments WHERE artifact_id = $1",
            artifact_id,
        )
        return int(value["total"] if value else 0)

    async def lock_review_comments(self, artifact_id: str) -> int:
        result = await self._advanced_pool().execute(
            """
            UPDATE review_comments
               SET locked_at = COALESCE(locked_at, now()),
                   updated_at = now()
             WHERE artifact_id = $1
               AND locked_at IS NULL
            """,
            artifact_id,
        )
        return int(result.rsplit(" ", 1)[-1])

    async def update_finding_state(
        self,
        finding_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                existing_event = await connection.fetchrow(
                    "SELECT * FROM review_finding_events WHERE idempotency_key = $1",
                    payload["idempotency_key"],
                )
                if existing_event:
                    if not _same_finding_event_request(existing_event, finding_id, payload):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    existing = await connection.fetchrow(
                        "SELECT * FROM review_findings WHERE id = $1",
                        finding_id,
                    )
                    return _record(existing) if existing else None
                finding = await connection.fetchrow(
                    "SELECT * FROM review_findings WHERE id = $1 FOR UPDATE",
                    finding_id,
                )
                if not finding:
                    return None
                if int(finding["version"]) != int(payload["expected_version"]):
                    raise ValueError(ArtifactErrorCode.FINDING_VERSION_CONFLICT.value)
                status = str(payload.get("status") or finding["status"])
                FindingStatus(status)
                correlation = (
                    dict(payload["correlation"])
                    if "correlation" in payload
                    else dict(finding["correlation"] or {})
                )
                affects_current_release = (
                    bool(payload["affects_current_release"])
                    if "affects_current_release" in payload
                    else bool(finding["affects_current_release"])
                )
                next_version = int(finding["version"]) + 1
                row = await connection.fetchrow(
                    """
                    UPDATE review_findings
                       SET status = $2,
                           correlation = $3::jsonb,
                           affects_current_release = $4,
                           status_actor_user_id = $5,
                           status_actor_nickname = $6,
                           status_updated_at = now(),
                           version = $7
                     WHERE id = $1
                 RETURNING *
                    """,
                    finding_id,
                    status,
                    correlation,
                    affects_current_release,
                    payload.get("actor_user_id"),
                    payload.get("actor_nickname", ""),
                    next_version,
                )
                event_type = _finding_event_type(finding, status, affects_current_release)
                await connection.execute(
                    """
                    INSERT INTO review_finding_events (
                        id, finding_id, artifact_id, type, from_status, to_status,
                        actor_user_id, actor_nickname, actor_source, reason,
                        metadata, idempotency_key
                    )
                    VALUES (
                        $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                        $11::jsonb, $12
                    )
                    """,
                    payload.get("id") or new_domain_id("finding_event"),
                    finding_id,
                    finding["artifact_id"],
                    event_type,
                    finding["status"],
                    status,
                    payload.get("actor_user_id"),
                    payload.get("actor_nickname", ""),
                    payload.get("actor_source", "user"),
                    payload.get("reason", ""),
                    dict(payload.get("metadata") or {}),
                    payload["idempotency_key"],
                )
        return _record(row)

    async def list_finding_events(self, artifact_id: str) -> list[dict[str, Any]]:
        rows = await self._advanced_pool().fetch(
            """
            SELECT * FROM review_finding_events
             WHERE artifact_id = $1
          ORDER BY created_at, id
            """,
            artifact_id,
        )
        return [_record(row) for row in rows]

    async def get_review_finding(self, artifact_id: str, finding_id: str) -> dict[str, Any] | None:
        row = await self._advanced_pool().fetchrow(
            "SELECT * FROM review_findings WHERE artifact_id = $1 AND id = $2",
            artifact_id,
            finding_id,
        )
        return _record(row) if row else None

    async def create_artifact_sbom(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                run = await connection.fetchrow(
                    "SELECT artifact_id FROM review_runs WHERE id = $1",
                    payload["run_id"],
                )
                if not run or str(run["artifact_id"]) != str(payload["artifact_id"]):
                    raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
                row = await connection.fetchrow(
                    """
                    INSERT INTO artifact_sboms (
                        id, artifact_id, run_id, format, document_sha256,
                        object_key, package_count, generator, tool_version
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    ON CONFLICT (artifact_id, run_id, format, document_sha256)
                    DO UPDATE SET document_sha256 = EXCLUDED.document_sha256
                      WHERE artifact_sboms.object_key = EXCLUDED.object_key
                    RETURNING *
                    """,
                    payload.get("id") or new_domain_id("sbom"),
                    payload["artifact_id"],
                    payload["run_id"],
                    payload["format"],
                    payload["document_sha256"],
                    payload["object_key"],
                    int(payload.get("package_count") or 0),
                    payload["generator"],
                    payload.get("tool_version", ""),
                )
                if not row:
                    raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
        return _record(row)

    async def list_artifact_sboms(self, artifact_id: str) -> list[dict[str, Any]]:
        rows = await self._advanced_pool().fetch(
            """
            SELECT * FROM artifact_sboms
             WHERE artifact_id = $1
          ORDER BY created_at, id
            """,
            artifact_id,
        )
        return [_record(row) for row in rows]

    async def list_review_history_records(
        self,
        artifact_id: str,
        *,
        limit: int,
        after: tuple[datetime, str, str] | None,
    ) -> list[dict[str, Any]]:
        after_time, after_type, after_id = after or (None, "", "")
        rows = await self._advanced_pool().fetch(
            """
            WITH history AS (
                SELECT run.id,
                       'run'::text AS type,
                       run.created_at AS occurred_at,
                       'system'::text AS source,
                       ''::text AS actor_nickname,
                       'system'::text AS actor_role,
                       COALESCE(run.idempotency_key, '') AS idempotency_key,
                       run.policy_version_id,
                       jsonb_build_object(
                           'run_type', run.type,
                           'status', run.status,
                           'attempt', run.attempt,
                           'summary', left(run.summary, 2000),
                           'error_code', run.error_code,
                           'tool_name', run.tool_name,
                           'tool_version', run.tool_version,
                           'ruleset_version', run.ruleset_version,
                           'model', run.model,
                           'coverage', run.coverage
                       ) AS payload
                  FROM review_runs run
                 WHERE run.artifact_id = $1

                UNION ALL

                SELECT finding.id,
                       'finding'::text,
                       finding.created_at,
                       finding.source,
                       ''::text,
                       'system'::text,
                       ''::text,
                       run.policy_version_id,
                       jsonb_build_object(
                           'finding_id', finding.id,
                           'run_id', finding.run_id,
                           'fingerprint', finding.fingerprint,
                           'rule_id', finding.rule_id,
                           'severity', finding.severity,
                           'category', finding.category,
                           'message', left(finding.message, 2000),
                           'file_path', finding.file_path,
                           'line_start', finding.line_start,
                           'line_end', finding.line_end,
                           'status', finding.status,
                           'deterministic', finding.deterministic,
                           'affects_current_release', finding.affects_current_release,
                           'correlation', finding.correlation
                       )
                  FROM review_findings finding
             LEFT JOIN review_runs run ON run.id = finding.run_id
                 WHERE finding.artifact_id = $1

                UNION ALL

                SELECT event.id,
                       'finding_event'::text,
                       event.created_at,
                       event.actor_source,
                       event.actor_nickname,
                       CASE WHEN event.actor_source = 'user' THEN 'admin' ELSE 'system' END,
                       event.idempotency_key,
                       run.policy_version_id,
                       jsonb_build_object(
                           'finding_id', event.finding_id,
                           'event_type', event.type,
                           'from_status', event.from_status,
                           'to_status', event.to_status,
                           'reason', left(event.reason, 2000),
                           'metadata', event.metadata
                       )
                  FROM review_finding_events event
                  JOIN review_findings finding ON finding.id = event.finding_id
             LEFT JOIN review_runs run ON run.id = finding.run_id
                 WHERE event.artifact_id = $1

                UNION ALL

                SELECT event.id,
                       'comment_event'::text,
                       event.created_at,
                       CASE WHEN event.actor_role = 'system' THEN 'system' ELSE 'user' END,
                       event.actor_nickname,
                       event.actor_role,
                       event.idempotency_key,
                       artifact.policy_version_id,
                       jsonb_build_object(
                           'thread_id', event.thread_id,
                           'event_type', event.type,
                           'body_preview', left(event.body, 500),
                           'expected_version', event.expected_version,
                           'resulting_version', event.resulting_version
                       )
                  FROM review_comment_events event
                  JOIN plugin_artifacts artifact ON artifact.id = event.artifact_id
                 WHERE event.artifact_id = $1

                UNION ALL

                SELECT decision.id,
                       'decision'::text,
                       decision.created_at,
                       decision.source,
                       decision.reviewer_nickname,
                       CASE WHEN decision.reviewer_user_id IS NULL THEN 'system' ELSE 'admin' END,
                       decision.idempotency_key,
                       decision.policy_version_id,
                       jsonb_build_object(
                           'action', decision.action,
                           'from_status', decision.from_status,
                           'to_status', decision.to_status,
                           'reason', left(decision.reason, 2000),
                           'policy_version', decision.policy_version,
                           'input_run_ids', decision.input_run_ids,
                           'input_fingerprints', decision.input_fingerprints,
                           'coverage_sha256', decision.coverage_sha256,
                           'metadata', decision.metadata
                       )
                  FROM review_decisions decision
                 WHERE decision.artifact_id = $1

                UNION ALL

                SELECT event.id,
                       'policy_event'::text,
                       event.created_at,
                       'user'::text,
                       event.actor_nickname,
                       'core_admin'::text,
                       event.idempotency_key,
                       event.policy_id,
                       jsonb_build_object(
                           'action', event.action,
                           'reason', left(event.reason, 2000),
                           'request_id', event.request_id,
                           'base_version', event.base_version
                       )
                  FROM review_policy_events event
                  JOIN plugin_artifacts artifact ON artifact.policy_version_id = event.policy_id
                 WHERE artifact.id = $1

                UNION ALL

                SELECT artifact.id || ':submitted',
                       'artifact_submitted'::text,
                       artifact.created_at,
                       'user'::text,
                       COALESCE(artifact.submitted_by_snapshot->>'nickname', ''),
                       'author'::text,
                       ''::text,
                       artifact.policy_version_id,
                       jsonb_build_object(
                           'source_type', artifact.source_type,
                           'source_ref', artifact.source_ref,
                           'source_commit_sha', artifact.source_commit_sha
                       )
                  FROM plugin_artifacts artifact
                 WHERE artifact.id = $1

                UNION ALL

                SELECT artifact.id || ':published',
                       'publication_published'::text,
                       artifact.published_at,
                       'system'::text,
                       ''::text,
                       'system'::text,
                       ''::text,
                       artifact.policy_version_id,
                       jsonb_build_object('publication_status', 'published')
                  FROM plugin_artifacts artifact
                 WHERE artifact.id = $1 AND artifact.published_at IS NOT NULL

                UNION ALL

                SELECT artifact.id || ':revoked',
                       'publication_revoked'::text,
                       artifact.revoked_at,
                       'system'::text,
                       ''::text,
                       'system'::text,
                       ''::text,
                       artifact.policy_version_id,
                       jsonb_build_object('publication_status', 'revoked')
                  FROM plugin_artifacts artifact
                 WHERE artifact.id = $1 AND artifact.revoked_at IS NOT NULL

                UNION ALL

                SELECT event.id,
                       CASE event.event_type
                           WHEN 'artifact_publish_failed' THEN 'publication_publish_failed'
                           ELSE 'publication_revoke_failed'
                       END,
                       event.created_at,
                       'system'::text,
                       ''::text,
                       'system'::text,
                       event.dedupe_key,
                       artifact.policy_version_id,
                       jsonb_strip_nulls(
                           jsonb_build_object(
                               'publication_status',
                               CASE event.event_type
                                   WHEN 'artifact_publish_failed' THEN 'publish_failed'
                                   ELSE 'revoke_failed'
                               END,
                               'code', event.payload->>'code'
                           )
                       )
                  FROM outbox_events event
                  JOIN plugin_artifacts artifact ON artifact.id = event.aggregate_id
                 WHERE event.aggregate_type = 'artifact'
                   AND event.aggregate_id = $1
                   AND event.event_type IN (
                       'artifact_publish_failed', 'artifact_revoke_failed'
                   )
            )
            SELECT id, type, occurred_at, source, actor_nickname, actor_role,
                   idempotency_key, policy_version_id, payload
              FROM history
             WHERE $2::timestamptz IS NULL
                OR (occurred_at, type, id) > ($2::timestamptz, $3::text, $4::text)
          ORDER BY occurred_at, type, id
             LIMIT $5
            """,
            artifact_id,
            after_time,
            after_type,
            after_id,
            limit,
        )
        return [_record(row) for row in rows]

    async def get_review_history_sources(self, artifact_id: str) -> dict[str, Any]:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            artifact = await connection.fetchrow(
                "SELECT * FROM plugin_artifacts WHERE id = $1",
                artifact_id,
            )
            runs = await connection.fetch(
                "SELECT * FROM review_runs WHERE artifact_id = $1 ORDER BY created_at, id",
                artifact_id,
            )
            finding_events = await connection.fetch(
                """
                SELECT * FROM review_finding_events
                 WHERE artifact_id = $1
              ORDER BY created_at, id
                """,
                artifact_id,
            )
            comment_events = await connection.fetch(
                """
                SELECT * FROM review_comment_events
                 WHERE artifact_id = $1
              ORDER BY created_at, id
                """,
                artifact_id,
            )
            decisions = await connection.fetch(
                """
                SELECT * FROM review_decisions
                 WHERE artifact_id = $1
              ORDER BY created_at, id
                """,
                artifact_id,
            )
            policy_events = await connection.fetch(
                """
                SELECT event.*
                  FROM review_policy_events event
                  JOIN plugin_artifacts artifact ON artifact.policy_version_id = event.policy_id
                 WHERE artifact.id = $1
              ORDER BY event.created_at, event.id
                """,
                artifact_id,
            )
        return {
            "artifact": _record(artifact) if artifact else None,
            "runs": [_record(row) for row in runs],
            "finding_events": [_record(row) for row in finding_events],
            "comment_events": [_record(row) for row in comment_events],
            "decisions": [_record(row) for row in decisions],
            "policy_events": [_record(row) for row in policy_events],
        }

    async def _validate_diff_trees(
        self,
        connection: ConnectionLike,
        artifact_id: str,
        base_artifact_id: str | None,
        current_tree_sha256: str,
        base_tree_sha256: str | None,
    ) -> None:
        current = await connection.fetchrow(
            "SELECT plugin_id, tree_sha256 FROM plugin_artifacts WHERE id = $1 FOR UPDATE",
            artifact_id,
        )
        if not current or str(current["tree_sha256"]) != current_tree_sha256:
            raise ValueError(ArtifactErrorCode.DIFF_TREE_CHANGED.value)
        if base_artifact_id is None:
            if base_tree_sha256 is not None:
                raise ValueError(ArtifactErrorCode.DIFF_BASE_INVALID.value)
            return
        base = await connection.fetchrow(
            "SELECT plugin_id, tree_sha256 FROM plugin_artifacts WHERE id = $1",
            base_artifact_id,
        )
        if (
            not base
            or str(base["plugin_id"]) != str(current["plugin_id"])
            or str(base["tree_sha256"]) != str(base_tree_sha256 or "")
        ):
            raise ValueError(ArtifactErrorCode.DIFF_BASE_INVALID.value)

    async def create_external_review_request(
        self,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    INSERT INTO external_review_requests (
                        request_id, artifact_id, attempt, reviewer_id, policy_version_id,
                        source_snapshot, target_snapshot, request_body, request_sha256,
                        phase, request_state, queue_deadline_at, deadline_at
                    )
                    SELECT $1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8, $9,
                        $10, 'active', $11::timestamptz, $12::timestamptz
                    WHERE NOT EXISTS (
                        SELECT 1 FROM external_review_requests WHERE request_id = $1
                    )
                    ON CONFLICT DO NOTHING
                    RETURNING *
                    """,
                    payload["request_id"],
                    payload["artifact_id"],
                    int(payload["attempt"]),
                    payload["reviewer_id"],
                    payload["policy_version_id"],
                    dict(payload.get("source_snapshot") or {}),
                    dict(payload.get("target_snapshot") or {}),
                    bytes(payload["request_body"]),
                    payload["request_sha256"],
                    str(payload.get("phase") or "pending_dispatch"),
                    payload["queue_deadline_at"],
                    payload["deadline_at"],
                )
                if row is not None:
                    return _record(row)
                existing = await connection.fetchrow(
                    "SELECT * FROM external_review_requests WHERE request_id = $1",
                    payload["request_id"],
                )
                if existing is not None:
                    _validate_external_review_request_replay(existing, payload)
                    return _record(existing)
                raise ValueError(ArtifactErrorCode.RUNTIME_DISPATCH_CONFLICT.value)

    async def get_external_review_request(self, request_id: str) -> dict[str, Any] | None:
        row = await self._advanced_pool().fetchrow(
            "SELECT * FROM external_review_requests WHERE request_id = $1",
            request_id,
        )
        return _record(row) if row else None

    async def get_active_external_review_request(self, artifact_id: str) -> dict[str, Any] | None:
        row = await self._advanced_pool().fetchrow(
            """
            SELECT * FROM external_review_requests
             WHERE artifact_id = $1 AND request_state = 'active'
            """,
            artifact_id,
        )
        return _record(row) if row else None

    async def list_external_review_requests(self, artifact_id: str) -> list[dict[str, Any]]:
        rows = await self._advanced_pool().fetch(
            """
            SELECT request_id, artifact_id, attempt, reviewer_id, policy_version_id,
                   source_snapshot, target_snapshot, external_job_id, phase, request_state,
                   last_sequence, queued_at, started_at, last_heartbeat_at,
                   last_reconciled_at, next_reconcile_at, queue_deadline_at,
                   execution_deadline_at, deadline_at, finished_at, terminal_status,
                   terminal_reason, superseded_at, superseded_by_request_id,
                   superseded_reason, created_at, updated_at
              FROM external_review_requests
             WHERE artifact_id = $1
          ORDER BY attempt DESC, created_at DESC
            """,
            artifact_id,
        )
        return [_record(row) for row in rows]

    async def update_external_review_request(
        self,
        request_id: str,
        *,
        expected_state: str | None,
        fields: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        updates = _validate_external_review_update_fields(fields)
        assignments = ", ".join(f"{key} = ${index + 2}" for index, key in enumerate(updates))
        params = [request_id, *updates.values()]
        condition = "request_id = $1"
        if expected_state is not None:
            params.append(expected_state)
            condition += f" AND request_state = ${len(params)}"
        row = await self._advanced_pool().fetchrow(
            f"""
            UPDATE external_review_requests
               SET {assignments}, updated_at = now()
             WHERE {condition}
            RETURNING *
            """,
            *params,
        )
        return _record(row) if row else None

    async def store_external_review_report(
        self,
        payload: Mapping[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                request = await connection.fetchrow(
                    """
                    SELECT artifact_id FROM external_review_requests
                     WHERE request_id = $1
                     FOR UPDATE
                    """,
                    payload["request_id"],
                )
                if request is None or str(request["artifact_id"]) != str(payload["artifact_id"]):
                    raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                existing = await connection.fetchrow(
                    """
                    SELECT * FROM external_review_reports
                     WHERE request_id = $1 AND sequence = $2
                    """,
                    payload["request_id"],
                    int(payload["sequence"]),
                )
                if existing is not None:
                    _validate_external_review_report_replay(existing, payload)
                    return _record(existing), False
                row = await connection.fetchrow(
                    """
                    INSERT INTO external_review_reports (
                        request_id, sequence, artifact_id, status, body, body_sha256
                    )
                    VALUES ($1, $2, $3, $4, $5, $6)
                    RETURNING *
                    """,
                    payload["request_id"],
                    int(payload["sequence"]),
                    payload["artifact_id"],
                    payload["status"],
                    bytes(payload["body"]),
                    payload["body_sha256"],
                )
        return _record(row), True

    async def list_external_review_reports(self, request_id: str) -> list[dict[str, Any]]:
        rows = await self._advanced_pool().fetch(
            """
            SELECT request_id, sequence, artifact_id, status, body, body_sha256, received_at
              FROM external_review_reports
             WHERE request_id = $1
          ORDER BY sequence ASC
            """,
            request_id,
        )
        return [_record(row) for row in rows]

    async def reserve_review_dispatch(
        self, request_id: str, job_id: str, worker_id: str, max_inflight: int
    ) -> bool:
        async with self._advanced_pool().acquire() as db, db.transaction():
            # Keep the capacity check and reservation atomic across all worker processes.
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended('review_dispatch', 0))")
            reserved = await db.fetchval(
                """SELECT target_snapshot ? 'dispatch_reserved' FROM external_review_requests
                    WHERE request_id=$1 AND request_state='active' AND phase='pending_dispatch'
                    FOR UPDATE""",
                request_id,
            )
            if reserved is None:
                return False
            if reserved:
                return True
            count = await db.fetchval(
                """SELECT count(*) FROM external_review_requests
                    WHERE request_state='active'
                      AND (phase <> 'pending_dispatch' OR target_snapshot ? 'dispatch_reserved')"""
            )
            if count >= max_inflight:
                await db.execute(
                    """UPDATE artifact_jobs SET status='queued', attempts=attempts-1,
                              available_at=now()+interval '2 seconds', updated_at=now(),
                              lease_owner=NULL, lease_expires_at=NULL
                        WHERE id=$1 AND status='running' AND lease_owner=$2""",
                    job_id,
                    worker_id,
                )
                return False
            await db.execute(
                """UPDATE external_review_requests
                      SET target_snapshot=target_snapshot || '{"dispatch_reserved":true}'::jsonb
                    WHERE request_id=$1""",
                request_id,
            )
            return True

    async def prune_review_progress(self, before: datetime) -> None:
        await self._advanced_pool().execute(
            """DELETE FROM external_review_reports p USING external_review_requests r
                WHERE p.request_id=r.request_id AND r.request_state <> 'active'
                  AND p.status IN ('queued', 'in_progress') AND p.received_at < $1""",
            before,
        )

    async def register_external_review_dispatch(
        self,
        *,
        artifact_id: str,
        request_payload: Mapping[str, Any],
        job_payload: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        pool = self._advanced_pool()
        request_id = str(request_payload["request_id"])
        request_body = bytes(request_payload["request_body"])
        request_sha256 = str(request_payload["request_sha256"])
        async with pool.acquire() as connection:
            async with connection.transaction():
                artifact = await connection.fetchrow(
                    "SELECT * FROM plugin_artifacts WHERE id = $1 FOR UPDATE",
                    artifact_id,
                )
                if (
                    artifact is None
                    or str(artifact["review_status"]) != ReviewStatus.SCANNING.value
                ):
                    raise ValueError("artifact_not_scanning")

                active = await connection.fetchrow(
                    """
                    SELECT * FROM external_review_requests
                     WHERE artifact_id = $1 AND request_state = 'active'
                     FOR UPDATE
                    """,
                    artifact_id,
                )
                if active is not None:
                    if (
                        str(active["request_id"]) == request_id
                        and str(active["request_sha256"]) == request_sha256
                        and bytes(active["request_body"]) == request_body
                    ):
                        policy_id = (
                            str(active["policy_version_id"] or artifact["policy_version_id"] or "")
                            or None
                        )
                        job_row = await self._pg_upsert_external_dispatch_job(
                            connection,
                            artifact_id=artifact_id,
                            policy_version_id=policy_id,
                            job_payload=job_payload,
                            idempotency_key=idempotency_key,
                        )
                        return {"request": _record(active), "job": _record(job_row)}
                    raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_ACTIVE.value)

                existing = await connection.fetchrow(
                    "SELECT * FROM external_review_requests WHERE request_id = $1 FOR UPDATE",
                    request_id,
                )
                if existing is not None:
                    _validate_external_review_request_replay(existing, request_payload)
                    existing_job = await connection.fetchrow(
                        "SELECT * FROM artifact_jobs WHERE idempotency_key = $1",
                        idempotency_key,
                    )
                    if existing_job is None:
                        raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_CONFLICT.value)
                    return {"request": _record(existing), "job": _record(existing_job)}

                policy_id = str(
                    request_payload.get("policy_version_id") or artifact["policy_version_id"] or ""
                )
                queued_at = _as_datetime(request_payload.get("queued_at")) or datetime.now(UTC)
                queue_deadline_at = _as_datetime(request_payload["queue_deadline_at"])
                deadline_at = _as_datetime(request_payload["deadline_at"])
                request_row = await connection.fetchrow(
                    """
                    INSERT INTO external_review_requests (
                        request_id, artifact_id, attempt, reviewer_id, policy_version_id,
                        source_snapshot, target_snapshot, request_body, request_sha256,
                        phase, request_state, queued_at, queue_deadline_at, deadline_at
                    )
                    VALUES (
                        $1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8, $9,
                        $10, 'active', $11::timestamptz, $12::timestamptz, $13::timestamptz
                    )
                    RETURNING *
                    """,
                    request_id,
                    artifact_id,
                    int(request_payload["attempt"]),
                    str(request_payload["reviewer_id"]),
                    policy_id,
                    dict(request_payload.get("source_snapshot") or {}),
                    dict(request_payload.get("target_snapshot") or {}),
                    request_body,
                    request_sha256,
                    str(request_payload.get("phase") or "pending_dispatch"),
                    queued_at,
                    queue_deadline_at,
                    deadline_at,
                )
                job_row = await self._pg_upsert_external_dispatch_job(
                    connection,
                    artifact_id=artifact_id,
                    policy_version_id=policy_id or None,
                    job_payload=job_payload,
                    idempotency_key=idempotency_key,
                )
        return {"request": _record(request_row), "job": _record(job_row)}

    async def apply_external_review_report(
        self,
        *,
        request_id: str,
        attempt: int,
        sequence: int,
        status: str,
        raw_body: bytes,
        body_sha256: str,
        report: Mapping[str, Any],
        evidence: Any = None,
        category_minimum_confidence: float = 0.8,
        next_attempt_payload: Mapping[str, Any] | None = None,
        next_reconcile_at: datetime | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if status not in {"queued", "in_progress", "completed", "degraded", "failed"}:
            raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_PAYLOAD_INVALID.value)
        now_dt = _effective_now(now)
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                owner = await connection.fetchrow(
                    "SELECT artifact_id FROM external_review_requests WHERE request_id = $1",
                    request_id,
                )
                if owner is None:
                    raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_NOT_FOUND.value)
                artifact_id = str(owner["artifact_id"])
                artifact = await connection.fetchrow(
                    "SELECT * FROM plugin_artifacts WHERE id = $1 FOR UPDATE",
                    artifact_id,
                )
                if artifact is None:
                    raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_NOT_FOUND.value)
                request_row = await connection.fetchrow(
                    "SELECT * FROM external_review_requests WHERE request_id = $1 FOR UPDATE",
                    request_id,
                )
                if request_row is None:
                    raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_NOT_FOUND.value)

                _validate_report_identity(request_row, attempt=attempt, report=report)
                last_seq = int(request_row["last_sequence"]) or None

                existing_report = await connection.fetchrow(
                    """
                    SELECT body, body_sha256
                      FROM external_review_reports
                     WHERE request_id = $1 AND sequence = $2
                    """,
                    request_id,
                    int(sequence),
                )
                if existing_report is not None:
                    if str(existing_report["body_sha256"]) != str(body_sha256) or bytes(
                        existing_report["body"]
                    ) != bytes(raw_body):
                        raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_CONFLICT.value)
                    return {
                        "applied": False,
                        "reason": _duplicate_report_reason(request_row, status),
                        "last_applied_sequence": last_seq,
                    }

                if str(request_row["request_state"]) == "cancelled":
                    return {
                        "applied": False,
                        "reason": "stale_request",
                        "last_applied_sequence": last_seq,
                    }
                if ReviewStatus(str(artifact["review_status"])) in TERMINAL_REVIEW_STATUSES:
                    if str(request_row["request_state"]) == "active":
                        await connection.execute(
                            """
                            UPDATE external_review_requests
                               SET request_state = 'terminal',
                                   phase = 'cancelled',
                                   terminal_status = 'manual_decided',
                                   terminal_reason = 'manual_decided',
                                   finished_at = $2::timestamptz,
                                   next_reconcile_at = NULL,
                                   updated_at = $2::timestamptz
                             WHERE request_id = $1 AND request_state = 'active'
                            """,
                            request_id,
                            now_dt,
                        )
                        await self._pg_cancel_external_review_jobs(
                            connection, artifact_id=artifact_id, now_dt=now_dt
                        )
                    return {
                        "applied": False,
                        "reason": "manual_decided",
                        "last_applied_sequence": last_seq,
                    }

                request_state = str(request_row["request_state"])
                if request_state == "superseded":
                    return {
                        "applied": False,
                        "reason": "superseded",
                        "last_applied_sequence": last_seq,
                    }
                if request_state == "cancelled":
                    return {
                        "applied": False,
                        "reason": "stale_request",
                        "last_applied_sequence": last_seq,
                    }
                if request_state == "terminal":
                    return {
                        "applied": False,
                        "reason": "already_terminal",
                        "last_applied_sequence": last_seq,
                    }

                if int(sequence) <= int(request_row["last_sequence"]):
                    return {
                        "applied": False,
                        "reason": "out_of_order",
                        "last_applied_sequence": last_seq,
                    }

                await connection.execute(
                    """
                    INSERT INTO external_review_reports (
                        request_id, sequence, artifact_id, status, body, body_sha256, received_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7::timestamptz)
                    """,
                    request_id,
                    int(sequence),
                    artifact_id,
                    status,
                    bytes(raw_body),
                    str(body_sha256),
                    now_dt,
                )

                if status in {"queued", "in_progress"}:
                    updates = _resolve_progress_updates(
                        request_row, status=status, report=report, now_dt=now_dt
                    )
                    effective_reconcile = (
                        _effective_now(next_reconcile_at)
                        if next_reconcile_at is not None
                        else request_row["next_reconcile_at"]
                    )
                    await connection.execute(
                        """
                        UPDATE external_review_requests
                           SET phase = $2,
                               last_sequence = $3,
                               started_at = $4::timestamptz,
                               execution_deadline_at = $5::timestamptz,
                               last_heartbeat_at = $6::timestamptz,
                               external_job_id = $7,
                               next_reconcile_at = $8::timestamptz,
                               target_snapshot = $9::jsonb,
                               updated_at = $10::timestamptz
                         WHERE request_id = $1
                        """,
                        request_id,
                        updates["phase"],
                        int(sequence),
                        updates["started_at"],
                        updates["execution_deadline_at"],
                        updates["last_heartbeat_at"],
                        updates["external_job_id"],
                        effective_reconcile,
                        updates["target_snapshot"],
                        now_dt,
                    )
                    return {
                        "applied": True,
                        "reason": "",
                        "last_applied_sequence": int(sequence),
                    }

                external_job_id = _extract_external_job_id(report) or str(
                    request_row["external_job_id"] or ""
                )
                terminal_reason = str(
                    report.get("error_code") or _evidence_attr(evidence, "retry_reason", "") or ""
                )
                report_started_at = _as_datetime(report.get("started_at"))
                queued_at = _as_datetime(request_row.get("queued_at"))
                if report_started_at is not None and queued_at is not None:
                    report_started_at = max(queued_at, report_started_at)
                if next_attempt_payload is not None:
                    new_req, new_job_payload, new_job_key = _next_attempt_fields(
                        request_row, next_attempt_payload, now_dt=now_dt
                    )
                    retry_reason = str(
                        next_attempt_payload.get("superseded_reason")
                        or _evidence_attr(evidence, "retry_reason", "")
                        or terminal_reason
                        or "retryable_failure"
                    )
                    await self._pg_cancel_external_review_jobs(
                        connection, artifact_id=artifact_id, now_dt=now_dt
                    )
                    await connection.execute(
                        """
                        UPDATE external_review_requests
                           SET request_state = 'superseded',
                               phase = $2,
                               terminal_status = $2,
                               terminal_reason = $3,
                               external_job_id = $4,
                               last_sequence = $5,
                               finished_at = $6::timestamptz,
                               superseded_at = $6::timestamptz,
                               superseded_by_request_id = NULL,
                               superseded_reason = $7,
                               next_reconcile_at = NULL,
                               started_at = COALESCE(started_at, $8::timestamptz),
                               updated_at = $6::timestamptz
                         WHERE request_id = $1
                        """,
                        request_id,
                        status,
                        terminal_reason,
                        external_job_id,
                        int(sequence),
                        now_dt,
                        retry_reason,
                        report_started_at,
                    )
                    await connection.execute(
                        """
                        INSERT INTO external_review_requests (
                            request_id, artifact_id, attempt, reviewer_id, policy_version_id,
                            source_snapshot, target_snapshot, request_body, request_sha256,
                            phase, request_state, queued_at, queue_deadline_at, deadline_at
                        )
                        VALUES (
                            $1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8, $9,
                            $10, 'active', $11::timestamptz, $12::timestamptz, $13::timestamptz
                        )
                        """,
                        new_req["request_id"],
                        new_req["artifact_id"],
                        new_req["attempt"],
                        new_req["reviewer_id"],
                        new_req["policy_version_id"],
                        new_req["source_snapshot"],
                        new_req["target_snapshot"],
                        new_req["request_body"],
                        new_req["request_sha256"],
                        new_req["phase"],
                        new_req["queued_at"],
                        new_req["queue_deadline_at"],
                        new_req["deadline_at"],
                    )
                    await connection.execute(
                        """
                        UPDATE external_review_requests
                           SET superseded_by_request_id = $2,
                               updated_at = $3::timestamptz
                         WHERE request_id = $1
                        """,
                        request_id,
                        new_req["request_id"],
                        now_dt,
                    )
                    dispatch_job = await self._pg_upsert_external_dispatch_job(
                        connection,
                        artifact_id=artifact_id,
                        policy_version_id=new_req["policy_version_id"] or None,
                        job_payload=new_job_payload,
                        idempotency_key=new_job_key,
                    )
                    return {
                        "applied": True,
                        "reason": "",
                        "last_applied_sequence": int(sequence),
                        "superseded_by_request_id": new_req["request_id"],
                        "dispatch_job_id": str(dispatch_job["id"]),
                    }

                if evidence is not None:
                    await self._pg_persist_external_evidence(
                        connection,
                        artifact_id=artifact_id,
                        policy_version_id=str(request_row["policy_version_id"]),
                        evidence=evidence,
                        now_dt=now_dt,
                    )
                    await self._pg_apply_category_suggestion(
                        connection,
                        artifact_id=artifact_id,
                        evidence=evidence,
                        minimum_confidence=category_minimum_confidence,
                    )

                await connection.execute(
                    """
                    UPDATE external_review_requests
                       SET request_state = 'terminal',
                           phase = $2,
                           terminal_status = $2,
                           terminal_reason = $3,
                           external_job_id = $4,
                           last_sequence = $5,
                           finished_at = $6::timestamptz,
                           next_reconcile_at = NULL,
                           started_at = COALESCE(started_at, $7::timestamptz),
                           updated_at = $6::timestamptz
                     WHERE request_id = $1
                    """,
                    request_id,
                    status,
                    terminal_reason,
                    external_job_id,
                    int(sequence),
                    now_dt,
                    report_started_at,
                )
                await self._pg_cancel_external_review_jobs(
                    connection, artifact_id=artifact_id, now_dt=now_dt
                )
                route_job_id = await self._pg_enqueue_route_review_once(
                    connection,
                    artifact_id=artifact_id,
                    policy_version_id=str(request_row["policy_version_id"]),
                    request_id=request_id,
                    terminal_status=status,
                )
                return {
                    "applied": True,
                    "reason": "",
                    "last_applied_sequence": int(sequence),
                    "route_job_id": route_job_id,
                }

    async def close_external_review_timeout(
        self,
        *,
        request_id: str,
        phase: str,
        terminal_status: str,
        terminal_reason: str,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        now_dt = _effective_now(now)
        pool = self._advanced_pool()
        async with pool.acquire() as connection:
            async with connection.transaction():
                owner = await connection.fetchrow(
                    "SELECT artifact_id FROM external_review_requests WHERE request_id = $1",
                    request_id,
                )
                if owner is None:
                    return None
                artifact_id = str(owner["artifact_id"])
                artifact = await connection.fetchrow(
                    "SELECT * FROM plugin_artifacts WHERE id = $1 FOR UPDATE",
                    artifact_id,
                )
                if (
                    artifact is None
                    or str(artifact["review_status"]) != ReviewStatus.SCANNING.value
                ):
                    return None
                request_row = await connection.fetchrow(
                    "SELECT * FROM external_review_requests WHERE request_id = $1 FOR UPDATE",
                    request_id,
                )
                if request_row is None or str(request_row["request_state"]) != "active":
                    return None

                updated = await connection.fetchrow(
                    """
                    UPDATE external_review_requests
                       SET request_state = 'terminal',
                           phase = $2,
                           terminal_status = $3,
                           terminal_reason = $4,
                           finished_at = $5::timestamptz,
                           next_reconcile_at = NULL,
                           updated_at = $5::timestamptz
                     WHERE request_id = $1
                       AND request_state = 'active'
                 RETURNING *
                    """,
                    request_id,
                    phase,
                    terminal_status,
                    terminal_reason,
                    now_dt,
                )
                if updated is None:
                    return None
                await self._pg_cancel_external_review_jobs(
                    connection, artifact_id=artifact_id, now_dt=now_dt
                )
                timeout_summary = {
                    "request_id": request_id,
                    "phase": phase,
                    "terminal_status": terminal_status,
                    "terminal_reason": terminal_reason,
                    "finished_at": now_dt.isoformat().replace("+00:00", "Z"),
                }
                await connection.execute(
                    """
                    UPDATE plugin_artifacts
                       SET review_coverage = review_coverage
                           || jsonb_build_object('external_review_timeout', $2::jsonb),
                           updated_at = $3::timestamptz
                     WHERE id = $1
                       AND NOT (review_coverage ? 'manual_approval')
                    """,
                    artifact_id,
                    timeout_summary,
                    now_dt,
                )
                route_job_id = await self._pg_enqueue_route_review_once(
                    connection,
                    artifact_id=artifact_id,
                    policy_version_id=str(request_row["policy_version_id"]),
                    request_id=request_id,
                    terminal_status=terminal_status,
                )
                return {"request": _record(updated), "route_job_id": route_job_id}

    async def list_due_external_review_requests(
        self,
        *,
        now: datetime | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        now_dt = _effective_now(now)
        bounded_limit = max(1, min(int(limit), 200))
        rows = await self._advanced_pool().fetch(
            """
            SELECT *
              FROM external_review_requests
             WHERE request_state = 'active'
               AND (
                   deadline_at <= $1::timestamptz
                   OR (
                       phase IN ('pending_dispatch', 'queued')
                       AND queue_deadline_at <= $1::timestamptz
                   )
                   OR (
                       phase = 'running'
                       AND execution_deadline_at IS NOT NULL
                       AND execution_deadline_at <= $1::timestamptz
                   )
                   OR (
                       phase IN ('queued', 'running')
                       AND (
                           next_reconcile_at IS NULL
                           OR next_reconcile_at <= $1::timestamptz
                           OR (
                               last_heartbeat_at IS NOT NULL
                               AND last_heartbeat_at + (
                                   (
                                       CASE
                                           WHEN (target_snapshot->>'heartbeat_stale_seconds') ~ '^[0-9]+$'
                                               THEN (target_snapshot->>'heartbeat_stale_seconds')::integer
                                           WHEN (target_snapshot->'time_limits'->>'heartbeat_stale_seconds') ~ '^[0-9]+$'
                                               THEN (target_snapshot->'time_limits'->>'heartbeat_stale_seconds')::integer
                                           ELSE 60
                                       END
                                   ) * interval '1 second'
                               ) <= $1::timestamptz
                           )
                       )
                   )
               )
          ORDER BY LEAST(
                       deadline_at,
                       COALESCE(execution_deadline_at, deadline_at),
                       queue_deadline_at,
                       COALESCE(next_reconcile_at, deadline_at)
                   ) ASC,
                   created_at ASC
             LIMIT $2
            """,
            now_dt,
            bounded_limit,
        )
        return [_record(row) for row in rows]

    @staticmethod
    async def _pg_upsert_external_dispatch_job(
        connection: ConnectionLike,
        *,
        artifact_id: str,
        policy_version_id: str | None,
        job_payload: Mapping[str, Any],
        idempotency_key: str,
    ) -> asyncpg.Record:
        row = await connection.fetchrow(
            """
            INSERT INTO artifact_jobs (
                id, artifact_id, type, payload, max_attempts,
                idempotency_key, policy_version_id, stage_name
            )
            VALUES (
                $1, $2, 'external_review_dispatch', $3::jsonb, 5,
                $4, $5, 'external_review_dispatch'
            )
            ON CONFLICT (idempotency_key) DO UPDATE
               SET idempotency_key = EXCLUDED.idempotency_key
            RETURNING *
            """,
            new_domain_id("job"),
            artifact_id,
            dict(job_payload or {}),
            idempotency_key,
            policy_version_id,
        )
        if row is None:
            raise RuntimeError("expected a PostgreSQL row")
        if (
            str(row["artifact_id"] or "") != artifact_id
            or str(row["type"]) != JobType.EXTERNAL_REVIEW_DISPATCH.value
            or (row["policy_version_id"] or None) != (policy_version_id or None)
        ):
            raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
        return row

    @staticmethod
    async def _pg_cancel_external_review_jobs(
        connection: ConnectionLike,
        *,
        artifact_id: str,
        now_dt: datetime,
    ) -> None:
        await connection.execute(
            """
            UPDATE artifact_jobs
               SET status = 'cancelled',
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   completed_at = $3::timestamptz,
                   updated_at = $3::timestamptz
             WHERE artifact_id = $1
               AND type = ANY($2::text[])
               AND status IN ('queued', 'running')
            """,
            artifact_id,
            list(_EXTERNAL_REVIEW_JOB_TYPES),
            now_dt,
        )

    @staticmethod
    async def _pg_enqueue_route_review_once(
        connection: ConnectionLike,
        *,
        artifact_id: str,
        policy_version_id: str,
        request_id: str,
        terminal_status: str,
    ) -> str:
        route_key, route_payload = _route_job_spec(
            artifact_id=artifact_id,
            policy_version_id=policy_version_id,
            request_id=request_id,
            terminal_status=terminal_status,
        )
        inserted = await connection.fetchrow(
            """
            INSERT INTO artifact_jobs (
                id, artifact_id, type, payload, max_attempts,
                idempotency_key, policy_version_id, stage_name
            )
            VALUES ($1, $2, 'route_review', $3::jsonb, 3, $4, $5, 'routing')
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """,
            new_domain_id("job"),
            artifact_id,
            route_payload,
            route_key,
            policy_version_id or None,
        )
        if inserted is not None:
            return str(inserted["id"])
        existing = await connection.fetchrow(
            "SELECT id FROM artifact_jobs WHERE idempotency_key = $1",
            route_key,
        )
        return str(existing["id"]) if existing else ""

    @staticmethod
    async def _pg_persist_external_evidence(
        connection: ConnectionLike,
        *,
        artifact_id: str,
        policy_version_id: str,
        evidence: Any,
        now_dt: datetime,
    ) -> None:
        runs = list(_evidence_attr(evidence, "runs", ()) or ())
        findings = list(_evidence_attr(evidence, "findings", ()) or ())
        run_id_map: dict[str, str] = {}
        run_type_by_id: dict[str, str] = {}
        first_run_id = ""
        for run in runs:
            original_id = str(run.get("id") or new_domain_id("run"))
            run_type = str(run["type"])
            run_status = str(run.get("status") or "succeeded")
            queued_at = _as_datetime(run.get("queued_at")) or now_dt
            started_at = _as_datetime(run.get("started_at"))
            completed_at = _as_datetime(run.get("completed_at")) or (
                now_dt if run_status in {"succeeded", "failed", "timed_out", "cancelled"} else None
            )
            saved_run = await connection.fetchrow(
                """
                INSERT INTO review_runs (
                    id, artifact_id, type, status, attempt, ruleset_version,
                    model, summary, raw_result, raw_result_key, error_code,
                    queued_at, started_at, completed_at, tool_name, tool_version,
                    policy_version_id, input_sha256, output_sha256, coverage,
                    prompt_version, result_schema_version, container_image_digest,
                    astrbot_version, python_version, platform,
                    dependency_snapshot_sha256, worker_id, idempotency_key
                )
                VALUES (
                    $1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10, $11,
                    $12::timestamptz, $13::timestamptz, $14::timestamptz, $15, $16,
                    $17, $18, $19, $20::jsonb, $21, $22, $23, $24, $25, $26,
                    $27, $28, $29
                )
                ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL
                DO UPDATE SET idempotency_key = EXCLUDED.idempotency_key
                RETURNING id, type
                """,
                original_id,
                artifact_id,
                run_type,
                run_status,
                int(run.get("attempt") or 1),
                str(run.get("ruleset_version") or ""),
                str(run.get("model") or ""),
                str(run.get("summary") or ""),
                dict(run.get("raw_result") or {}),
                run.get("raw_result_key"),
                str(run.get("error_code") or ""),
                queued_at,
                started_at,
                completed_at,
                str(run.get("tool_name") or ""),
                str(run.get("tool_version") or ""),
                str(run.get("policy_version_id") or policy_version_id) or None,
                str(run.get("input_sha256") or ""),
                str(run.get("output_sha256") or ""),
                dict(run.get("coverage") or {}),
                str(run.get("prompt_version") or ""),
                str(run.get("result_schema_version") or ""),
                str(run.get("container_image_digest") or ""),
                str(run.get("astrbot_version") or ""),
                str(run.get("python_version") or ""),
                str(run.get("platform") or ""),
                str(run.get("dependency_snapshot_sha256") or ""),
                str(run.get("worker_id") or ""),
                run.get("idempotency_key"),
            )
            if saved_run is None:
                raise RuntimeError("expected a PostgreSQL row")
            persisted_id = str(saved_run["id"])
            run_id_map[original_id] = persisted_id
            run_type_by_id[persisted_id] = str(saved_run["type"])
            if not first_run_id:
                first_run_id = persisted_id

        for finding in findings:
            raw_run_id = str(finding.get("run_id") or "")
            resolved_run_id = run_id_map.get(raw_run_id) or (
                raw_run_id if raw_run_id in run_type_by_id else first_run_id
            )
            if not resolved_run_id:
                continue
            default_source = _external_finding_source_for_run(
                run_type_by_id.get(resolved_run_id, "static")
            )
            raw_source = str(finding.get("source") or default_source)
            source = raw_source if raw_source in _VALID_FINDING_SOURCES else default_source
            await connection.execute(
                """
                INSERT INTO review_findings (
                    id, artifact_id, run_id, fingerprint, rule_id, file_path,
                    line_start, line_end, severity, category, message, suggestion,
                    evidence_excerpt, confidence, status, metadata, source,
                    deterministic, file_id, file_sha256,
                    affects_current_release, correlation
                )
                VALUES (
                    $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                    $13, $14, $15, $16::jsonb, $17, $18, $19, $20,
                    $21, $22::jsonb
                )
                ON CONFLICT (artifact_id, fingerprint) DO UPDATE
                   SET run_id = EXCLUDED.run_id,
                       rule_id = EXCLUDED.rule_id,
                       file_path = EXCLUDED.file_path,
                       line_start = EXCLUDED.line_start,
                       line_end = EXCLUDED.line_end,
                       severity = EXCLUDED.severity,
                       category = EXCLUDED.category,
                       message = EXCLUDED.message,
                       suggestion = EXCLUDED.suggestion,
                       evidence_excerpt = EXCLUDED.evidence_excerpt,
                       confidence = EXCLUDED.confidence,
                       metadata = EXCLUDED.metadata,
                       source = EXCLUDED.source,
                       deterministic = EXCLUDED.deterministic,
                       file_id = EXCLUDED.file_id,
                       file_sha256 = EXCLUDED.file_sha256,
                       correlation = (
                           (
                               COALESCE(review_findings.correlation, '{}'::jsonb)
                               - 'verification' - 'egress' - 'dependency'
                           )
                           || CASE WHEN EXCLUDED.correlation ? 'verification'
                                   THEN jsonb_build_object(
                                       'verification', EXCLUDED.correlation->'verification'
                                   )
                                   ELSE '{}'::jsonb END
                           || CASE WHEN EXCLUDED.correlation ? 'egress'
                                   THEN jsonb_build_object(
                                       'egress', EXCLUDED.correlation->'egress'
                                   )
                                   ELSE '{}'::jsonb END
                           || CASE WHEN EXCLUDED.correlation ? 'dependency'
                                   THEN jsonb_build_object(
                                       'dependency', EXCLUDED.correlation->'dependency'
                                   )
                                   ELSE '{}'::jsonb END
                       )
                """,
                finding.get("id") or new_domain_id("finding"),
                artifact_id,
                resolved_run_id,
                str(finding["fingerprint"]),
                str(finding.get("rule_id") or ""),
                str(finding.get("file_path") or ""),
                finding.get("line_start"),
                finding.get("line_end"),
                str(finding["severity"]),
                str(finding.get("category") or ""),
                str(finding["message"]),
                str(finding.get("suggestion") or ""),
                str(finding.get("evidence_excerpt") or ""),
                finding.get("confidence"),
                str(finding.get("status") or "open"),
                dict(finding.get("metadata") or {}),
                source,
                bool(finding.get("deterministic", source != "llm")),
                finding.get("file_id"),
                finding.get("file_sha256"),
                bool(finding.get("affects_current_release")),
                dict(finding.get("correlation") or {}),
            )

        suggested_category = str(_evidence_attr(evidence, "suggested_category", "") or "").strip()
        if suggested_category:
            await connection.execute(
                """
                UPDATE plugin_artifacts
                   SET suggested_category = $2,
                       category_confidence = $3,
                       category_reason = $4,
                       updated_at = $5::timestamptz
                 WHERE id = $1
                """,
                artifact_id,
                suggested_category,
                _evidence_attr(evidence, "category_confidence", None),
                str(_evidence_attr(evidence, "category_reason", "") or ""),
                now_dt,
            )

    @staticmethod
    async def _pg_apply_category_suggestion(
        connection: Any,
        *,
        artifact_id: str,
        evidence: Any,
        minimum_confidence: float,
    ) -> None:
        suggested_category = str(_evidence_attr(evidence, "suggested_category", "") or "").strip()
        confidence = _evidence_attr(evidence, "category_confidence", None)
        if (
            not suggested_category
            or confidence is None
            or not _verified_category_suggestion(evidence, suggested_category, confidence)
        ):
            return
        category_reason = str(_evidence_attr(evidence, "category_reason", "") or "")
        await connection.execute(
            """
            WITH target AS (
                SELECT p.id,
                       (
                           $2 <> 'other'
                           AND $3::numeric >= $5::numeric
                           AND (
                               p.category_source = 'ai'
                               OR (
                                   p.category = 'other'
                                   AND p.category_source = 'user'
                                   AND COALESCE(p.metadata->>'category_explicit', 'true') = 'false'
                               )
                           )
                       ) AS should_apply
                  FROM market_plugins p
                  JOIN plugin_artifacts a ON a.plugin_id = p.id
                 WHERE a.id = $1
                 FOR UPDATE OF p
            )
            UPDATE market_plugins p
               SET suggested_category = $2,
                   category_confidence = $3::numeric,
                   category_reason = $4,
                   category = CASE WHEN target.should_apply THEN $2 ELSE p.category END,
                   category_source = CASE
                       WHEN target.should_apply THEN 'ai'
                       ELSE p.category_source
                   END,
                   updated_at = now()
              FROM target
             WHERE p.id = target.id
            """,
            artifact_id,
            suggested_category,
            confidence,
            category_reason,
            minimum_confidence,
        )

    def _advanced_pool(self) -> asyncpg.Pool:
        return self.store._pool()


async def _upsert_runtime_finding(
    connection: Any,
    artifact_id: str,
    run_id: str,
    finding: Mapping[str, Any],
) -> None:
    await connection.fetchrow(
        """
        INSERT INTO review_findings (
            id, artifact_id, run_id, fingerprint, rule_id, file_path,
            line_start, line_end, severity, category, message, suggestion,
            evidence_excerpt, confidence, status, metadata, source,
            deterministic, file_id, file_sha256,
            affects_current_release, correlation
        )
        VALUES (
            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
            $13, $14, $15, $16::jsonb, 'runtime', $17, $18, $19,
            $20, $21::jsonb
        )
        ON CONFLICT (artifact_id, fingerprint) DO UPDATE
           SET run_id = EXCLUDED.run_id,
               rule_id = EXCLUDED.rule_id,
               file_path = EXCLUDED.file_path,
               line_start = EXCLUDED.line_start,
               line_end = EXCLUDED.line_end,
               severity = EXCLUDED.severity,
               category = EXCLUDED.category,
               message = EXCLUDED.message,
               suggestion = EXCLUDED.suggestion,
               evidence_excerpt = EXCLUDED.evidence_excerpt,
               confidence = EXCLUDED.confidence,
               metadata = EXCLUDED.metadata,
               source = EXCLUDED.source,
               deterministic = EXCLUDED.deterministic,
               file_id = EXCLUDED.file_id,
               file_sha256 = EXCLUDED.file_sha256
        """,
        finding.get("id") or new_domain_id("finding"),
        artifact_id,
        run_id,
        finding["fingerprint"],
        finding.get("rule_id", ""),
        finding.get("file_path", ""),
        finding.get("line_start"),
        finding.get("line_end"),
        finding["severity"],
        finding.get("category", ""),
        finding["message"],
        finding.get("suggestion", ""),
        finding.get("evidence_excerpt", ""),
        finding.get("confidence"),
        finding.get("status", "open"),
        dict(finding.get("metadata") or {}),
        bool(finding.get("deterministic", True)),
        finding.get("file_id"),
        finding.get("file_sha256"),
        bool(finding.get("affects_current_release")),
        dict(finding.get("correlation") or {}),
    )


def _verified_category_suggestion(evidence: Any, suggested_category: str, confidence: Any) -> bool:
    if bool(_evidence_attr(evidence, "has_deterministic_blocker", False)):
        return False
    if str(_evidence_attr(evidence, "source_verification_scope", "") or "") == "unverified":
        return False
    dispatched_category = str(_evidence_attr(evidence, "dispatched_category", "") or "").strip()
    if dispatched_category and dispatched_category != "other":
        return False
    runs = _evidence_attr(evidence, "runs", ())
    if not isinstance(runs, Sequence):
        return False
    decision_run = next(
        (run for run in runs if isinstance(run, Mapping) and run.get("type") == "decision_model"),
        None,
    )
    if decision_run is None or str(decision_run.get("status") or "") != "succeeded":
        return False
    coverage = decision_run.get("coverage")
    if not isinstance(coverage, Mapping) or coverage.get("outcome") != "completed":
        return False
    raw_result = decision_run.get("raw_result")
    if not isinstance(raw_result, Mapping):
        return False
    raw_category = str(raw_result.get("suggested_category") or "").strip()
    raw_confidence = raw_result.get("category_confidence")
    return (
        suggested_category != "other"
        and raw_category == suggested_category
        and isinstance(raw_confidence, (int, float))
        and not isinstance(raw_confidence, bool)
        and isinstance(confidence, (int, float))
        and not isinstance(confidence, bool)
        and math.isclose(float(raw_confidence), float(confidence))
    )


class InMemoryAdvancedReviewRepositoryMixin:
    _lock: Any
    store: Any
    artifacts: dict[str, dict[str, Any]]
    files: dict[str, list[dict[str, Any]]]
    runs: dict[str, dict[str, Any]]
    findings: dict[str, list[dict[str, Any]]]
    jobs: dict[str, dict[str, Any]]
    decisions: dict[str, dict[str, Any]]
    outbox: dict[str, dict[str, Any]]
    policies: dict[str, dict[str, Any]]
    policy_events: dict[str, dict[str, Any]]
    worker_heartbeats: dict[tuple[str, str], dict[str, Any]]
    diffs: dict[str, list[dict[str, Any]]]
    dependency_edges: dict[str, list[dict[str, Any]]]
    dispatches: dict[str, dict[str, Any]]
    review_comments: dict[str, dict[str, Any]]
    comment_events: dict[str, dict[str, Any]]
    finding_events: dict[str, dict[str, Any]]
    sboms: dict[str, dict[str, Any]]
    external_review_requests: dict[str, dict[str, Any]]
    external_review_reports: dict[tuple[str, int], dict[str, Any]]
    replace_findings: Any

    def _plugin(self, plugin_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def _memory_apply_category_suggestion(
        self,
        *,
        artifact_id: str,
        evidence: Any,
        minimum_confidence: float,
    ) -> None:
        suggested_category = str(_evidence_attr(evidence, "suggested_category", "") or "").strip()
        confidence = _evidence_attr(evidence, "category_confidence", None)
        if (
            not suggested_category
            or confidence is None
            or not _verified_category_suggestion(evidence, suggested_category, confidence)
        ):
            return
        artifact = self.artifacts.get(artifact_id)
        if artifact is None or artifact["review_status"] != ReviewStatus.SCANNING.value:
            return
        plugin = self._plugin(str(artifact["plugin_id"]))
        if plugin is None:
            raise RuntimeError("artifact_plugin_missing")
        should_apply = (
            suggested_category != "other"
            and confidence >= minimum_confidence
            and (
                plugin.get("category_source") == "ai"
                or (
                    plugin.get("category", "other") == "other"
                    and plugin.get("category_source", "user") == "user"
                    and plugin.get("category_explicit") is False
                )
            )
        )
        category_reason = str(_evidence_attr(evidence, "category_reason", "") or "")
        patch = {
            "suggested_category": suggested_category,
            "category_confidence": confidence,
            "category_reason": category_reason,
        }
        if should_apply:
            patch.update({"category": suggested_category, "category_source": "ai"})
        updater = getattr(self.store, "update_plugin_metadata", None)
        if updater is None or updater(str(artifact["plugin_id"]), patch) is None:
            raise RuntimeError("artifact_plugin_store_unavailable")
        artifact.update(patch)

    async def create_review_policy(
        self,
        payload: Mapping[str, Any],
        event: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            repeated_event = None
            if event:
                repeated_event = next(
                    (
                        item
                        for item in self.policy_events.values()
                        if item["idempotency_key"] == event["idempotency_key"]
                    ),
                    None,
                )
            policy = next(
                (item for item in self.policies.values() if item["version"] == payload["version"]),
                None,
            )
            if (
                repeated_event
                and event is not None
                and (
                    not policy
                    or repeated_event["policy_id"] != policy["id"]
                    or repeated_event["action"] != str(event["action"])
                )
            ):
                raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
            if policy:
                if (
                    policy["policy_sha256"] != payload["policy_sha256"]
                    or policy["schema_version"] != str(payload["schema_version"])
                    or str(policy.get("base_policy_id") or "")
                    != str(payload.get("base_policy_id") or "")
                ):
                    raise ValueError(ArtifactErrorCode.REVIEW_POLICY_VERSION_CONFLICT.value)
            else:
                base_policy_id = payload.get("base_policy_id")
                if base_policy_id and str(base_policy_id) not in self.policies:
                    raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
                if (
                    payload.get("status", ReviewPolicyStatus.DRAFT.value)
                    == ReviewPolicyStatus.ACTIVE.value
                    and payload.get("is_default", True)
                    and any(
                        item["status"] == ReviewPolicyStatus.ACTIVE.value and item["is_default"]
                        for item in self.policies.values()
                    )
                ):
                    raise ValueError(ArtifactErrorCode.REVIEW_POLICY_ACTIVATION_CONFLICT.value)
                now = _utc_now()
                policy = {
                    "id": str(payload.get("id") or new_domain_id("policy")),
                    "version": str(payload["version"]),
                    "schema_version": str(payload["schema_version"]),
                    "status": str(payload.get("status") or ReviewPolicyStatus.DRAFT.value),
                    "is_default": bool(payload.get("is_default", True)),
                    "policy": dict(payload.get("policy") or {}),
                    "policy_sha256": str(payload["policy_sha256"]),
                    "base_policy_id": base_policy_id,
                    "created_by_user_id": payload.get("created_by_user_id"),
                    "created_by_nickname": str(payload.get("created_by_nickname") or ""),
                    "validation_summary": dict(payload.get("validation_summary") or {}),
                    "validated_at": payload.get("validated_at"),
                    "activated_at": payload.get("activated_at"),
                    "retired_at": payload.get("retired_at"),
                    "created_at": now,
                    "updated_at": now,
                }
                self.policies[policy["id"]] = policy
            if event:
                self._append_review_policy_event_locked(policy["id"], event)
            return deepcopy(policy)

    async def get_review_policy(self, policy_id: str) -> dict[str, Any] | None:
        policy = self.policies.get(policy_id)
        return deepcopy(policy) if policy else None

    async def get_active_review_policy(self) -> dict[str, Any] | None:
        active = [
            policy
            for policy in self.policies.values()
            if policy["status"] == "active" and policy["is_default"]
        ]
        active.sort(
            key=lambda item: (item.get("activated_at") or "", item["created_at"]), reverse=True
        )
        return deepcopy(active[0]) if active else None

    async def list_review_policies(self, limit: int, offset: int) -> list[dict[str, Any]]:
        values = sorted(
            self.policies.values(),
            key=lambda item: (item["created_at"], item["id"]),
            reverse=True,
        )
        return deepcopy(values[offset : offset + limit])

    async def upsert_review_worker_heartbeat(
        self,
        *,
        worker_kind: str,
        worker_id: str,
        components: Mapping[str, Any],
        ttl_seconds: int,
        capacity: int,
        active_count: int,
        queue_length: int = 0,
        sampled_at: Any = None,
        heartbeat_id: str = "",
        instance_id: str = "",
        tool_versions: Mapping[str, Any] | None = None,
        ruleset_updated_at: Any = None,
    ) -> dict[str, Any]:
        heartbeat = normalize_worker_heartbeat(
            worker_kind=worker_kind,
            worker_id=worker_id,
            components=components,
            ttl_seconds=ttl_seconds,
            capacity=capacity,
            active_count=active_count,
            queue_length=queue_length,
            sampled_at=sampled_at,
            heartbeat_id=heartbeat_id,
            instance_id=instance_id,
            tool_versions=tool_versions,
            ruleset_updated_at=ruleset_updated_at,
        )
        async with self._lock:
            now = datetime.now(UTC)
            key = (heartbeat["worker_kind"], heartbeat["worker_id"])
            previous = self.worker_heartbeats.get(key)
            if heartbeat["worker_kind"] == "external_reviewer" and previous:
                if previous.get("heartbeat_id") == heartbeat["heartbeat_id"]:
                    return {"applied": False, "reason": "replayed"}
                if previous.get("sampled_at"):
                    current_sampled_at = timestamp(heartbeat["sampled_at"])
                    previous_sampled_at = timestamp(previous["sampled_at"])
                    if (
                        current_sampled_at is not None
                        and previous_sampled_at is not None
                        and current_sampled_at <= previous_sampled_at
                    ):
                        return {"applied": False, "reason": "stale_sample"}
            row = {
                "worker_kind": heartbeat["worker_kind"],
                "worker_id": heartbeat["worker_id"],
                "components": deepcopy(heartbeat["components"]),
                "capacity": heartbeat["capacity"],
                "active_count": heartbeat["active_count"],
                "queue_length": heartbeat["queue_length"],
                "sampled_at": heartbeat["sampled_at"] or None,
                "heartbeat_id": heartbeat["heartbeat_id"],
                "instance_id": heartbeat["instance_id"],
                "tool_versions": deepcopy(heartbeat["tool_versions"]),
                "ruleset_updated_at": heartbeat["ruleset_updated_at"] or None,
                "observed_at": now,
                "expires_at": now + timedelta(seconds=heartbeat["ttl_seconds"]),
                "created_at": previous["created_at"] if previous else now,
                "updated_at": now,
            }
            self.worker_heartbeats[key] = row
            if heartbeat["worker_kind"] == "external_reviewer":
                return {**_record(row), "applied": True, "reason": ""}
            return _record(row)

    async def prune_expired_review_worker_heartbeats(self, older_than: datetime) -> int:
        """Delete review worker heartbeats that expired before the retention cutoff."""
        async with self._lock:
            deleted = 0
            for key, heartbeat in list(self.worker_heartbeats.items()):
                expires_at = _as_datetime(heartbeat.get("expires_at"))
                if expires_at is not None and expires_at < older_than:
                    self.worker_heartbeats.pop(key, None)
                    deleted += 1
            return deleted

    async def list_review_worker_heartbeats(self, limit: int = 100) -> list[dict[str, Any]]:
        now = datetime.now(UTC)
        items = [
            {**deepcopy(item), "live": (_as_datetime(item.get("expires_at")) or now) > now}
            for item in self.worker_heartbeats.values()
        ]
        items.sort(
            key=lambda item: (
                str(item["worker_kind"]),
                not bool(item["live"]),
                -(_as_datetime(item["observed_at"]) or now).timestamp(),
                str(item["worker_id"]),
            )
        )
        return [_record(item) for item in items[: max(1, min(int(limit), 100))]]

    async def create_external_review_request(
        self,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        async with self._lock:
            request_id = str(payload["request_id"])
            existing = self.external_review_requests.get(request_id)
            if existing is not None:
                _validate_external_review_request_replay(existing, payload)
                return deepcopy(existing)
            artifact_id = str(payload["artifact_id"])
            attempt = int(payload["attempt"])
            if any(
                item["artifact_id"] == artifact_id
                and (item["request_state"] == "active" or int(item["attempt"]) == attempt)
                for item in self.external_review_requests.values()
            ):
                raise ValueError(ArtifactErrorCode.RUNTIME_DISPATCH_CONFLICT.value)
            now = datetime.now(UTC)
            row = {
                "request_id": request_id,
                "artifact_id": artifact_id,
                "attempt": attempt,
                "reviewer_id": str(payload["reviewer_id"]),
                "policy_version_id": str(payload["policy_version_id"]),
                "source_snapshot": deepcopy(dict(payload.get("source_snapshot") or {})),
                "target_snapshot": deepcopy(dict(payload.get("target_snapshot") or {})),
                "request_body": bytes(payload["request_body"]),
                "request_sha256": str(payload["request_sha256"]),
                "external_job_id": "",
                "phase": str(payload.get("phase") or "pending_dispatch"),
                "request_state": "active",
                "last_sequence": 0,
                "queued_at": payload.get("queued_at") or now,
                "started_at": payload.get("started_at"),
                "last_heartbeat_at": None,
                "last_reconciled_at": None,
                "next_reconcile_at": None,
                "reconcile_backoff_seconds": 0,
                "queue_deadline_at": payload["queue_deadline_at"],
                "execution_deadline_at": payload.get("execution_deadline_at"),
                "deadline_at": payload["deadline_at"],
                "finished_at": None,
                "terminal_status": "",
                "terminal_reason": "",
                "superseded_at": None,
                "superseded_by_request_id": None,
                "superseded_reason": "",
                "created_at": now,
                "updated_at": now,
            }
            self.external_review_requests[request_id] = row
            return deepcopy(row)

    async def get_external_review_request(self, request_id: str) -> dict[str, Any] | None:
        row = self.external_review_requests.get(request_id)
        return deepcopy(row) if row else None

    async def get_active_external_review_request(self, artifact_id: str) -> dict[str, Any] | None:
        for item in self.external_review_requests.values():
            if item["artifact_id"] == artifact_id and item["request_state"] == "active":
                return deepcopy(item)
        return None

    async def list_external_review_requests(self, artifact_id: str) -> list[dict[str, Any]]:
        rows = [
            deepcopy(item)
            for item in self.external_review_requests.values()
            if item["artifact_id"] == artifact_id
        ]
        rows.sort(key=lambda item: (item["attempt"], item["created_at"]), reverse=True)
        return rows

    async def update_external_review_request(
        self,
        request_id: str,
        *,
        expected_state: str | None,
        fields: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        updates = _validate_external_review_update_fields(fields)
        async with self._lock:
            row = self.external_review_requests.get(request_id)
            if not row:
                return None
            if expected_state is not None and row["request_state"] != expected_state:
                return None
            for key, value in updates.items():
                row[key] = deepcopy(value)
            row["updated_at"] = datetime.now(UTC)
            return deepcopy(row)

    async def store_external_review_report(
        self,
        payload: Mapping[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        async with self._lock:
            key = (str(payload["request_id"]), int(payload["sequence"]))
            request = self.external_review_requests.get(key[0])
            if request is None or str(request["artifact_id"]) != str(payload["artifact_id"]):
                raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
            existing = self.external_review_reports.get(key)
            if existing is not None:
                _validate_external_review_report_replay(existing, payload)
                return deepcopy(existing), False
            row = {
                "request_id": key[0],
                "sequence": key[1],
                "artifact_id": str(payload["artifact_id"]),
                "status": str(payload["status"]),
                "body": bytes(payload["body"]),
                "body_sha256": str(payload["body_sha256"]),
                "received_at": datetime.now(UTC),
            }
            self.external_review_reports[key] = row
            return deepcopy(row), True

    async def list_external_review_reports(self, request_id: str) -> list[dict[str, Any]]:
        rows = [
            deepcopy(item)
            for item in self.external_review_reports.values()
            if item["request_id"] == request_id
        ]
        rows.sort(key=lambda item: item["sequence"])
        return rows

    async def reserve_review_dispatch(
        self, request_id: str, job_id: str, worker_id: str, max_inflight: int
    ) -> bool:
        async with self._lock:
            row = self.external_review_requests.get(request_id)
            if not row or row["request_state"] != "active" or row["phase"] != "pending_dispatch":
                return False
            if row["target_snapshot"].get("dispatch_reserved"):
                return True
            count = sum(
                1
                for req in self.external_review_requests.values()
                if req["request_state"] == "active"
                and (
                    req["phase"] != "pending_dispatch"
                    or req["target_snapshot"].get("dispatch_reserved")
                )
            )
            if count >= max_inflight:
                job = self.jobs[job_id]
                if job["status"] == "running" and job["lease_owner"] == worker_id:
                    job.update(
                        status="queued",
                        attempts=job["attempts"] - 1,
                        available_at=(datetime.now(UTC) + timedelta(seconds=2)).isoformat(),
                        lease_owner=None,
                        lease_expires_at=None,
                    )
                return False
            row["target_snapshot"]["dispatch_reserved"] = True
            return True

    async def prune_review_progress(self, before: datetime) -> None:
        async with self._lock:
            for key, report in list(self.external_review_reports.items()):
                row = self.external_review_requests[report["request_id"]]
                if (
                    row["request_state"] != "active"
                    and report["status"] in {"queued", "in_progress"}
                    and report["received_at"] < before
                ):
                    del self.external_review_reports[key]

    async def register_external_review_dispatch(
        self,
        *,
        artifact_id: str,
        request_payload: Mapping[str, Any],
        job_payload: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        request_id = str(request_payload["request_id"])
        request_body = bytes(request_payload["request_body"])
        request_sha256 = str(request_payload["request_sha256"])
        async with self._lock:
            artifact = self.artifacts.get(artifact_id)
            if (
                artifact is None
                or str(artifact.get("review_status") or "") != ReviewStatus.SCANNING.value
            ):
                raise ValueError("artifact_not_scanning")

            active = next(
                (
                    item
                    for item in self.external_review_requests.values()
                    if item["artifact_id"] == artifact_id and item["request_state"] == "active"
                ),
                None,
            )
            if active is not None:
                if (
                    str(active["request_id"]) == request_id
                    and str(active["request_sha256"]) == request_sha256
                    and bytes(active["request_body"]) == request_body
                ):
                    policy_id = (
                        str(
                            active.get("policy_version_id")
                            or artifact.get("policy_version_id")
                            or ""
                        )
                        or None
                    )
                    job_row = self._memory_upsert_external_dispatch_job(
                        artifact_id=artifact_id,
                        policy_version_id=policy_id,
                        job_payload=job_payload,
                        idempotency_key=idempotency_key,
                    )
                    return {"request": _record(active), "job": deepcopy(job_row)}
                raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_ACTIVE.value)

            existing = self.external_review_requests.get(request_id)
            if existing is not None:
                _validate_external_review_request_replay(existing, request_payload)
                existing_job = next(
                    (
                        item
                        for item in self.jobs.values()
                        if item["idempotency_key"] == idempotency_key
                    ),
                    None,
                )
                if existing_job is None:
                    raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_CONFLICT.value)
                return {"request": _record(existing), "job": deepcopy(existing_job)}

            attempt = int(request_payload["attempt"])
            if any(
                item["artifact_id"] == artifact_id and int(item["attempt"]) == attempt
                for item in self.external_review_requests.values()
            ):
                raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_CONFLICT.value)

            now_dt = datetime.now(UTC)
            policy_id = str(
                request_payload.get("policy_version_id") or artifact.get("policy_version_id") or ""
            )
            queued_at = _as_datetime(request_payload.get("queued_at")) or now_dt
            request_row = {
                "request_id": request_id,
                "artifact_id": artifact_id,
                "attempt": attempt,
                "reviewer_id": str(request_payload["reviewer_id"]),
                "policy_version_id": policy_id,
                "source_snapshot": deepcopy(dict(request_payload.get("source_snapshot") or {})),
                "target_snapshot": deepcopy(dict(request_payload.get("target_snapshot") or {})),
                "request_body": request_body,
                "request_sha256": request_sha256,
                "external_job_id": "",
                "phase": str(request_payload.get("phase") or "pending_dispatch"),
                "request_state": "active",
                "last_sequence": 0,
                "queued_at": queued_at,
                "started_at": _as_datetime(request_payload.get("started_at")),
                "last_heartbeat_at": None,
                "last_reconciled_at": None,
                "next_reconcile_at": None,
                "reconcile_backoff_seconds": 0,
                "queue_deadline_at": _as_datetime(request_payload["queue_deadline_at"]) or now_dt,
                "execution_deadline_at": _as_datetime(request_payload.get("execution_deadline_at")),
                "deadline_at": _as_datetime(request_payload["deadline_at"]) or now_dt,
                "finished_at": None,
                "terminal_status": "",
                "terminal_reason": "",
                "superseded_at": None,
                "superseded_by_request_id": None,
                "superseded_reason": "",
                "created_at": now_dt,
                "updated_at": now_dt,
            }
            self.external_review_requests[request_id] = request_row
            job_row = self._memory_upsert_external_dispatch_job(
                artifact_id=artifact_id,
                policy_version_id=policy_id or None,
                job_payload=job_payload,
                idempotency_key=idempotency_key,
            )
            return {"request": _record(request_row), "job": deepcopy(job_row)}

    async def apply_external_review_report(
        self,
        *,
        request_id: str,
        attempt: int,
        sequence: int,
        status: str,
        raw_body: bytes,
        body_sha256: str,
        report: Mapping[str, Any],
        evidence: Any = None,
        category_minimum_confidence: float = 0.8,
        next_attempt_payload: Mapping[str, Any] | None = None,
        next_reconcile_at: datetime | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if status not in {"queued", "in_progress", "completed", "degraded", "failed"}:
            raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_PAYLOAD_INVALID.value)
        now_dt = _effective_now(now)
        async with self._lock:
            request_row = self.external_review_requests.get(request_id)
            if request_row is None:
                raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_NOT_FOUND.value)
            artifact_id = str(request_row["artifact_id"])
            artifact = self.artifacts.get(artifact_id)
            if artifact is None:
                raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_NOT_FOUND.value)

            _validate_report_identity(request_row, attempt=attempt, report=report)
            last_seq = int(request_row.get("last_sequence") or 0) or None

            report_key = (request_id, int(sequence))
            existing_report = self.external_review_reports.get(report_key)
            if existing_report is not None:
                if str(existing_report["body_sha256"]) != str(body_sha256) or bytes(
                    existing_report["body"]
                ) != bytes(raw_body):
                    raise ValueError(ArtifactErrorCode.EXTERNAL_REVIEW_CONFLICT.value)
                return {
                    "applied": False,
                    "reason": _duplicate_report_reason(request_row, status),
                    "last_applied_sequence": last_seq,
                }

            if str(request_row["request_state"]) == "cancelled":
                return {
                    "applied": False,
                    "reason": "stale_request",
                    "last_applied_sequence": last_seq,
                }
            if ReviewStatus(str(artifact["review_status"])) in TERMINAL_REVIEW_STATUSES:
                if str(request_row["request_state"]) == "active":
                    request_row.update(
                        {
                            "request_state": "terminal",
                            "phase": "cancelled",
                            "terminal_status": "manual_decided",
                            "terminal_reason": "manual_decided",
                            "finished_at": now_dt,
                            "next_reconcile_at": None,
                            "updated_at": now_dt,
                        }
                    )
                    self._memory_cancel_external_review_jobs(artifact_id=artifact_id, now_dt=now_dt)
                return {
                    "applied": False,
                    "reason": "manual_decided",
                    "last_applied_sequence": last_seq,
                }

            request_state = str(request_row["request_state"])
            if request_state == "superseded":
                return {
                    "applied": False,
                    "reason": "superseded",
                    "last_applied_sequence": last_seq,
                }
            if request_state == "cancelled":
                return {
                    "applied": False,
                    "reason": "stale_request",
                    "last_applied_sequence": last_seq,
                }
            if request_state == "terminal":
                return {
                    "applied": False,
                    "reason": "already_terminal",
                    "last_applied_sequence": last_seq,
                }

            if int(sequence) <= int(request_row.get("last_sequence") or 0):
                return {
                    "applied": False,
                    "reason": "out_of_order",
                    "last_applied_sequence": last_seq,
                }

            self.external_review_reports[report_key] = {
                "request_id": request_id,
                "sequence": int(sequence),
                "artifact_id": artifact_id,
                "status": status,
                "body": bytes(raw_body),
                "body_sha256": str(body_sha256),
                "received_at": now_dt,
            }

            if status in {"queued", "in_progress"}:
                updates = _resolve_progress_updates(
                    request_row, status=status, report=report, now_dt=now_dt
                )
                effective_reconcile = (
                    _effective_now(next_reconcile_at)
                    if next_reconcile_at is not None
                    else request_row.get("next_reconcile_at")
                )
                request_row.update(
                    {
                        "phase": updates["phase"],
                        "last_sequence": int(sequence),
                        "started_at": updates["started_at"],
                        "execution_deadline_at": updates["execution_deadline_at"],
                        "last_heartbeat_at": updates["last_heartbeat_at"],
                        "external_job_id": updates["external_job_id"],
                        "next_reconcile_at": effective_reconcile,
                        "target_snapshot": updates["target_snapshot"],
                        "updated_at": now_dt,
                    }
                )
                return {
                    "applied": True,
                    "reason": "",
                    "last_applied_sequence": int(sequence),
                }

            external_job_id = _extract_external_job_id(report) or str(
                request_row.get("external_job_id") or ""
            )
            terminal_reason = str(
                report.get("error_code") or _evidence_attr(evidence, "retry_reason", "") or ""
            )
            report_started_at = _as_datetime(report.get("started_at"))
            queued_at = _as_datetime(request_row.get("queued_at"))
            if report_started_at is not None and queued_at is not None:
                report_started_at = max(queued_at, report_started_at)
            resolved_started_at = _as_datetime(request_row.get("started_at")) or report_started_at
            if next_attempt_payload is not None:
                new_req, new_job_payload, new_job_key = _next_attempt_fields(
                    request_row, next_attempt_payload, now_dt=now_dt
                )
                retry_reason = str(
                    next_attempt_payload.get("superseded_reason")
                    or _evidence_attr(evidence, "retry_reason", "")
                    or terminal_reason
                    or "retryable_failure"
                )
                self._memory_cancel_external_review_jobs(artifact_id=artifact_id, now_dt=now_dt)
                request_row.update(
                    {
                        "request_state": "superseded",
                        "phase": status,
                        "terminal_status": status,
                        "terminal_reason": terminal_reason,
                        "external_job_id": external_job_id,
                        "last_sequence": int(sequence),
                        "started_at": resolved_started_at,
                        "finished_at": now_dt,
                        "superseded_at": now_dt,
                        "superseded_by_request_id": None,
                        "superseded_reason": retry_reason,
                        "next_reconcile_at": None,
                        "updated_at": now_dt,
                    }
                )
                new_request_row = {
                    "request_id": new_req["request_id"],
                    "artifact_id": new_req["artifact_id"],
                    "attempt": new_req["attempt"],
                    "reviewer_id": new_req["reviewer_id"],
                    "policy_version_id": new_req["policy_version_id"],
                    "source_snapshot": new_req["source_snapshot"],
                    "target_snapshot": new_req["target_snapshot"],
                    "request_body": new_req["request_body"],
                    "request_sha256": new_req["request_sha256"],
                    "external_job_id": "",
                    "phase": new_req["phase"],
                    "request_state": "active",
                    "last_sequence": 0,
                    "queued_at": new_req["queued_at"],
                    "started_at": None,
                    "last_heartbeat_at": None,
                    "last_reconciled_at": None,
                    "next_reconcile_at": None,
                    "reconcile_backoff_seconds": 0,
                    "queue_deadline_at": new_req["queue_deadline_at"],
                    "execution_deadline_at": None,
                    "deadline_at": new_req["deadline_at"],
                    "finished_at": None,
                    "terminal_status": "",
                    "terminal_reason": "",
                    "superseded_at": None,
                    "superseded_by_request_id": None,
                    "superseded_reason": "",
                    "created_at": now_dt,
                    "updated_at": now_dt,
                }
                self.external_review_requests[new_req["request_id"]] = new_request_row
                request_row["superseded_by_request_id"] = new_req["request_id"]
                dispatch_job = self._memory_upsert_external_dispatch_job(
                    artifact_id=artifact_id,
                    policy_version_id=new_req["policy_version_id"] or None,
                    job_payload=new_job_payload,
                    idempotency_key=new_job_key,
                )
                return {
                    "applied": True,
                    "reason": "",
                    "last_applied_sequence": int(sequence),
                    "superseded_by_request_id": new_req["request_id"],
                    "dispatch_job_id": str(dispatch_job["id"]),
                }

            if evidence is not None:
                artifact_snapshot = deepcopy(artifact)
                runs_snapshot = deepcopy(self.runs)
                findings_snapshot = deepcopy(self.findings)
                plugin = self._plugin(str(artifact["plugin_id"]))
                plugin_snapshot = deepcopy(plugin) if isinstance(plugin, dict) else None
                try:
                    self._memory_persist_external_evidence(
                        artifact=artifact,
                        policy_version_id=str(request_row["policy_version_id"]),
                        evidence=evidence,
                        now_dt=now_dt,
                    )
                    self._memory_apply_category_suggestion(
                        artifact_id=artifact_id,
                        evidence=evidence,
                        minimum_confidence=category_minimum_confidence,
                    )
                except Exception:
                    artifact.clear()
                    artifact.update(artifact_snapshot)
                    self.runs.clear()
                    self.runs.update(runs_snapshot)
                    self.findings.clear()
                    self.findings.update(findings_snapshot)
                    if isinstance(plugin, dict) and plugin_snapshot is not None:
                        plugin.clear()
                        plugin.update(plugin_snapshot)
                    self.external_review_reports.pop(report_key, None)
                    raise

            request_row.update(
                {
                    "request_state": "terminal",
                    "phase": status,
                    "terminal_status": status,
                    "terminal_reason": terminal_reason,
                    "external_job_id": external_job_id,
                    "last_sequence": int(sequence),
                    "started_at": resolved_started_at,
                    "finished_at": now_dt,
                    "next_reconcile_at": None,
                    "updated_at": now_dt,
                }
            )
            self._memory_cancel_external_review_jobs(artifact_id=artifact_id, now_dt=now_dt)
            route_job_id = self._memory_enqueue_route_review_once(
                artifact_id=artifact_id,
                policy_version_id=str(request_row["policy_version_id"]),
                request_id=request_id,
                terminal_status=status,
                now_dt=now_dt,
            )
            return {
                "applied": True,
                "reason": "",
                "last_applied_sequence": int(sequence),
                "route_job_id": route_job_id,
            }

    async def close_external_review_timeout(
        self,
        *,
        request_id: str,
        phase: str,
        terminal_status: str,
        terminal_reason: str,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        now_dt = _effective_now(now)
        async with self._lock:
            request_row = self.external_review_requests.get(request_id)
            if request_row is None or str(request_row["request_state"]) != "active":
                return None
            artifact_id = str(request_row["artifact_id"])
            artifact = self.artifacts.get(artifact_id)
            if (
                artifact is None
                or str(artifact.get("review_status") or "") != ReviewStatus.SCANNING.value
            ):
                return None

            request_row.update(
                {
                    "request_state": "terminal",
                    "phase": phase,
                    "terminal_status": terminal_status,
                    "terminal_reason": terminal_reason,
                    "finished_at": now_dt,
                    "next_reconcile_at": None,
                    "updated_at": now_dt,
                }
            )
            self._memory_cancel_external_review_jobs(artifact_id=artifact_id, now_dt=now_dt)
            now_iso = now_dt.isoformat().replace("+00:00", "Z")
            coverage = dict(artifact.get("review_coverage") or {})
            if "manual_approval" not in coverage:
                coverage["external_review_timeout"] = {
                    "request_id": request_id,
                    "phase": phase,
                    "terminal_status": terminal_status,
                    "terminal_reason": terminal_reason,
                    "finished_at": now_iso,
                }
                artifact["review_coverage"] = coverage
                artifact["updated_at"] = now_iso
            route_job_id = self._memory_enqueue_route_review_once(
                artifact_id=artifact_id,
                policy_version_id=str(request_row["policy_version_id"]),
                request_id=request_id,
                terminal_status=terminal_status,
                now_dt=now_dt,
            )
            return {"request": _record(request_row), "route_job_id": route_job_id}

    async def list_due_external_review_requests(
        self,
        *,
        now: datetime | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        now_dt = _effective_now(now)
        bounded_limit = max(1, min(int(limit), 200))
        async with self._lock:
            due = [
                item
                for item in self.external_review_requests.values()
                if _is_external_request_due(item, now_dt)
            ]

            def _sort_key(item: Mapping[str, Any]) -> tuple[datetime, datetime]:
                deadline = _as_datetime(item.get("deadline_at")) or now_dt
                candidates = [deadline]
                for field in ("execution_deadline_at", "queue_deadline_at", "next_reconcile_at"):
                    parsed = _as_datetime(item.get(field))
                    if parsed is not None:
                        candidates.append(parsed)
                created = _as_datetime(item.get("created_at")) or now_dt
                return min(candidates), created

            due.sort(key=_sort_key)
            return [_record(item) for item in due[:bounded_limit]]

    def _memory_upsert_external_dispatch_job(
        self,
        *,
        artifact_id: str,
        policy_version_id: str | None,
        job_payload: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        for job in self.jobs.values():
            if job["idempotency_key"] == idempotency_key:
                if (
                    str(job.get("artifact_id") or "") != artifact_id
                    or str(job.get("type") or "") != JobType.EXTERNAL_REVIEW_DISPATCH.value
                    or (job.get("policy_version_id") or None) != (policy_version_id or None)
                ):
                    raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                return job
        now = _utc_now()
        job = {
            "id": new_domain_id("job"),
            "artifact_id": artifact_id,
            "type": JobType.EXTERNAL_REVIEW_DISPATCH.value,
            "status": JobStatus.QUEUED.value,
            "payload": dict(job_payload or {}),
            "attempts": 0,
            "max_attempts": 5,
            "available_at": now,
            "lease_owner": None,
            "lease_expires_at": None,
            "idempotency_key": idempotency_key,
            "policy_version_id": policy_version_id,
            "run_id": None,
            "stage_name": "external_review_dispatch",
            "last_error_code": "",
            "last_error": "",
            "created_at": now,
            "updated_at": now,
            "completed_at": None,
        }
        self.jobs[job["id"]] = job
        return job

    def _memory_cancel_external_review_jobs(
        self,
        *,
        artifact_id: str,
        now_dt: datetime,
    ) -> None:
        now_iso = now_dt.isoformat().replace("+00:00", "Z")
        for job in self.jobs.values():
            if (
                job.get("artifact_id") == artifact_id
                and job.get("type") in _EXTERNAL_REVIEW_JOB_TYPES
                and job.get("status") in {JobStatus.QUEUED.value, JobStatus.RUNNING.value}
            ):
                job.update(
                    {
                        "status": JobStatus.CANCELLED.value,
                        "lease_owner": None,
                        "lease_expires_at": None,
                        "completed_at": now_iso,
                        "updated_at": now_iso,
                    }
                )

    def _memory_enqueue_route_review_once(
        self,
        *,
        artifact_id: str,
        policy_version_id: str,
        request_id: str,
        terminal_status: str,
        now_dt: datetime,
    ) -> str:
        route_key, route_payload = _route_job_spec(
            artifact_id=artifact_id,
            policy_version_id=policy_version_id,
            request_id=request_id,
            terminal_status=terminal_status,
        )
        for existing in self.jobs.values():
            if existing["idempotency_key"] == route_key:
                return str(existing["id"])
        now_iso = now_dt.isoformat().replace("+00:00", "Z")
        job_id = new_domain_id("job")
        self.jobs[job_id] = {
            "id": job_id,
            "artifact_id": artifact_id,
            "type": JobType.ROUTE_REVIEW.value,
            "status": JobStatus.QUEUED.value,
            "payload": route_payload,
            "attempts": 0,
            "max_attempts": 3,
            "available_at": now_iso,
            "lease_owner": None,
            "lease_expires_at": None,
            "idempotency_key": route_key,
            "policy_version_id": policy_version_id or None,
            "run_id": None,
            "stage_name": "routing",
            "last_error_code": "",
            "last_error": "",
            "created_at": now_iso,
            "updated_at": now_iso,
            "completed_at": None,
        }
        return job_id

    def _memory_persist_external_evidence(
        self,
        *,
        artifact: dict[str, Any],
        policy_version_id: str,
        evidence: Any,
        now_dt: datetime,
    ) -> None:
        artifact_id = str(artifact["id"])
        now_iso = now_dt.isoformat().replace("+00:00", "Z")
        runs = list(_evidence_attr(evidence, "runs", ()) or ())
        findings = list(_evidence_attr(evidence, "findings", ()) or ())
        run_id_map: dict[str, str] = {}
        run_type_by_id: dict[str, str] = {}
        first_run_id = ""
        for run in runs:
            original_id = str(run.get("id") or new_domain_id("run"))
            idem_key = run.get("idempotency_key")
            existing = (
                next(
                    (
                        item
                        for item in self.runs.values()
                        if item.get("idempotency_key") == idem_key
                    ),
                    None,
                )
                if idem_key
                else None
            )
            if existing is not None:
                persisted_id = str(existing["id"])
                run_id_map[original_id] = persisted_id
                run_type_by_id[persisted_id] = str(existing["type"])
                if not first_run_id:
                    first_run_id = persisted_id
                continue
            run_type = str(run["type"])
            run_status = str(run.get("status") or "succeeded")
            queued_at = _serialize(_as_datetime(run.get("queued_at")) or now_dt)
            started_at = _serialize(_as_datetime(run.get("started_at")))
            completed_at = _serialize(
                _as_datetime(run.get("completed_at"))
                or (
                    now_dt
                    if run_status in {"succeeded", "failed", "timed_out", "cancelled"}
                    else None
                )
            )
            saved_run = {
                "id": original_id,
                "artifact_id": artifact_id,
                "type": run_type,
                "status": run_status,
                "attempt": int(run.get("attempt") or 1),
                "ruleset_version": str(run.get("ruleset_version") or ""),
                "model": str(run.get("model") or ""),
                "summary": str(run.get("summary") or ""),
                "raw_result": deepcopy(dict(run.get("raw_result") or {})),
                "raw_result_key": run.get("raw_result_key"),
                "error_code": str(run.get("error_code") or ""),
                "tool_name": str(run.get("tool_name") or ""),
                "tool_version": str(run.get("tool_version") or ""),
                "policy_version_id": str(run.get("policy_version_id") or policy_version_id) or None,
                "input_sha256": str(run.get("input_sha256") or ""),
                "output_sha256": str(run.get("output_sha256") or ""),
                "coverage": deepcopy(dict(run.get("coverage") or {})),
                "prompt_version": str(run.get("prompt_version") or ""),
                "result_schema_version": str(run.get("result_schema_version") or ""),
                "container_image_digest": str(run.get("container_image_digest") or ""),
                "astrbot_version": str(run.get("astrbot_version") or ""),
                "python_version": str(run.get("python_version") or ""),
                "platform": str(run.get("platform") or ""),
                "dependency_snapshot_sha256": str(run.get("dependency_snapshot_sha256") or ""),
                "worker_id": str(run.get("worker_id") or ""),
                "idempotency_key": idem_key,
                "queued_at": queued_at,
                "started_at": started_at,
                "completed_at": completed_at,
                "created_at": now_iso,
            }
            self.runs[original_id] = saved_run
            run_id_map[original_id] = original_id
            run_type_by_id[original_id] = run_type
            if not first_run_id:
                first_run_id = original_id

        existing_by_fp: dict[str, dict[str, Any]] = {
            str(item["fingerprint"]): item
            for values in self.findings.values()
            for item in values
            if item["artifact_id"] == artifact_id
        }
        for finding in findings:
            raw_run_id = str(finding.get("run_id") or "")
            resolved_run_id = run_id_map.get(raw_run_id) or (
                raw_run_id if raw_run_id in run_type_by_id else first_run_id
            )
            if not resolved_run_id:
                continue
            fingerprint = str(finding["fingerprint"])
            previous = existing_by_fp.get(fingerprint)
            for list_run_id, values in list(self.findings.items()):
                self.findings[list_run_id] = [
                    item
                    for item in values
                    if not (
                        item["artifact_id"] == artifact_id
                        and str(item["fingerprint"]) == fingerprint
                    )
                ]
            default_source = _external_finding_source_for_run(
                run_type_by_id.get(resolved_run_id, "static")
            )
            raw_source = str(finding.get("source") or default_source)
            source = raw_source if raw_source in _VALID_FINDING_SOURCES else default_source
            saved_finding = {
                **(deepcopy(previous) if previous else {}),
                "id": str(
                    (previous or {}).get("id") or finding.get("id") or new_domain_id("finding")
                ),
                "artifact_id": artifact_id,
                "run_id": resolved_run_id,
                "fingerprint": fingerprint,
                "rule_id": str(finding.get("rule_id") or ""),
                "file_path": str(finding.get("file_path") or ""),
                "line_start": finding.get("line_start"),
                "line_end": finding.get("line_end"),
                "severity": str(finding["severity"]),
                "category": str(finding.get("category") or ""),
                "message": str(finding["message"]),
                "suggestion": str(finding.get("suggestion") or ""),
                "evidence_excerpt": str(finding.get("evidence_excerpt") or ""),
                "confidence": finding.get("confidence"),
                "metadata": deepcopy(dict(finding.get("metadata") or {})),
                "source": source,
                "deterministic": bool(finding.get("deterministic", source != "llm")),
                "file_id": finding.get("file_id"),
                "file_sha256": finding.get("file_sha256"),
                "status": str((previous or {}).get("status") or finding.get("status") or "open"),
                "affects_current_release": bool(
                    (previous or {}).get(
                        "affects_current_release",
                        finding.get("affects_current_release", False),
                    )
                ),
                "correlation": (
                    _merge_finding_correlation(
                        (previous or {}).get("correlation"), finding.get("correlation")
                    )
                    if previous is not None
                    else deepcopy(dict(finding.get("correlation") or {}))
                ),
                "status_actor_user_id": (previous or {}).get("status_actor_user_id"),
                "status_actor_nickname": str((previous or {}).get("status_actor_nickname") or ""),
                "status_updated_at": (previous or {}).get("status_updated_at"),
                "version": int((previous or {}).get("version") or 1),
                "created_at": (previous or {}).get("created_at") or now_iso,
            }
            self.findings.setdefault(resolved_run_id, []).append(saved_finding)
            existing_by_fp[fingerprint] = saved_finding

        suggested_category = str(_evidence_attr(evidence, "suggested_category", "") or "").strip()
        if suggested_category:
            artifact["suggested_category"] = suggested_category
            artifact["category_confidence"] = _evidence_attr(evidence, "category_confidence", None)
            artifact["category_reason"] = str(_evidence_attr(evidence, "category_reason", "") or "")
            artifact["updated_at"] = now_iso

    async def list_latest_review_tool_runs(self) -> list[dict[str, Any]]:
        latest_runs: dict[str, dict[str, Any]] = {}
        observed_types = {
            "runtime",
            "llm_package",
            "llm_file",
            "llm_summary",
            "clamav",
            "yara",
            "dependency",
            "archive_verify",
            "egress_observation",
            "decision_model",
            "triage_small_llm",
            "ocr_deep_review",
            "pyright_typecheck",
        }
        for run in self.runs.values():
            run_type = str(run.get("type") or "")
            if run_type not in observed_types:
                continue
            latest_at = timestamp(run.get("completed_at") or run.get("created_at"))
            current = latest_runs.get(run_type)
            current_at = timestamp(
                (current or {}).get("completed_at") or (current or {}).get("created_at")
            )
            if latest_at and (current_at is None or latest_at > current_at):
                latest_runs[run_type] = deepcopy(run)
        return [deepcopy(item) for _, item in sorted(latest_runs.items())]

    async def get_review_observability_snapshot(self, since: datetime) -> dict[str, Any]:
        normalized_since = since.astimezone(UTC)
        now = datetime.now(UTC)
        queue_counts: dict[tuple[str, str], int] = {}
        for job in self.jobs.values():
            status = str(job.get("status") or "")
            if status in METRIC_JOB_STATUSES:
                key = (str(job.get("type") or ""), status)
                queue_counts[key] = queue_counts.get(key, 0) + 1

        stage_data: dict[str, dict[str, Any]] = {}
        latest_runs: dict[str, dict[str, Any]] = {}
        observed_types = {
            "runtime",
            "llm_package",
            "llm_file",
            "llm_summary",
            "clamav",
            "yara",
            "dependency",
            "archive_verify",
            "egress_observation",
            "triage_small_llm",
            "ocr_deep_review",
        }
        for run in self.runs.values():
            created = timestamp(run.get("queued_at") or run.get("created_at"))
            run_type = str(run.get("type") or "")
            status = str(run.get("status") or "")
            if run_type in observed_types:
                latest_at = timestamp(run.get("completed_at") or run.get("created_at"))
                current = latest_runs.get(run_type)
                current_at = timestamp(
                    (current or {}).get("completed_at") or (current or {}).get("created_at")
                )
                if latest_at and (current_at is None or latest_at > current_at):
                    latest_runs[run_type] = deepcopy(run)
            if created is None or created < normalized_since or status not in METRIC_RUN_STATUSES:
                continue
            entry = stage_data.setdefault(
                run_type,
                {"sample_count": 0, "failure_count": 0, "timeout_count": 0, "durations": []},
            )
            entry["sample_count"] += 1
            entry["failure_count"] += int(status == "failed")
            entry["timeout_count"] += int(status == "timed_out")
            started = timestamp(run.get("started_at"))
            completed = timestamp(run.get("completed_at"))
            if started and completed and completed >= started:
                entry["durations"].append((completed - started).total_seconds() * 1000)

        waiting = [
            artifact
            for artifact in self.artifacts.values()
            if artifact.get("review_status") == "pending_review"
        ]
        wait_seconds = []
        for artifact in waiting:
            started = timestamp(
                artifact.get("automated_review_completed_at")
                or artifact.get("updated_at")
                or artifact.get("created_at")
            )
            if started:
                wait_seconds.append(max(0.0, (now - started).total_seconds()))

        routing_counts: dict[tuple[str, str], int] = {}
        for decision in self.decisions.values():
            created = timestamp(decision.get("created_at"))
            if created and created >= normalized_since:
                key = (str(decision.get("action") or ""), str(decision.get("source") or ""))
                routing_counts[key] = routing_counts.get(key, 0) + 1

        revoke_counts: dict[str, int] = {}
        for job in self.jobs.values():
            created = timestamp(job.get("created_at"))
            if job.get("type") == "revoke" and created and created >= normalized_since:
                status = str(job.get("status") or "")
                revoke_counts[status] = revoke_counts.get(status, 0) + 1

        stages = []
        for run_type, entry in sorted(stage_data.items()):
            durations = entry.pop("durations")
            stages.append(
                {
                    "type": run_type,
                    **entry,
                    "average_duration_ms": (sum(durations) / len(durations) if durations else 0.0),
                    "p95_duration_ms": percentile_cont(durations, 0.95),
                }
            )
        queued_times: list[datetime] = []
        for request_row in self.external_review_requests.values():
            if request_row["request_state"] == "active" and request_row["phase"] in {
                "pending_dispatch",
                "queued",
            }:
                queued_at = _as_datetime(request_row["queued_at"])
                if queued_at is not None:
                    queued_times.append(queued_at)

        return {
            "window_started_at": normalized_since,
            "oldest_queued_at": min(queued_times, default=None),
            "queue": [
                {"type": key[0], "status": key[1], "count": count}
                for key, count in sorted(queue_counts.items())
            ],
            "stages": stages,
            "manual_wait": {
                "waiting_count": len(waiting),
                "average_wait_seconds": (
                    sum(wait_seconds) / len(wait_seconds) if wait_seconds else 0.0
                ),
                "max_wait_seconds": max(wait_seconds, default=0.0),
            },
            "routing": [
                {"action": key[0], "source": key[1], "count": count}
                for key, count in sorted(routing_counts.items())
            ],
            "revoke": [
                {"status": status, "count": count}
                for status, count in sorted(revoke_counts.items())
            ],
            "latest_tool_runs": [deepcopy(item) for _, item in sorted(latest_runs.items())],
        }

    async def append_review_policy_event(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        async with self._lock:
            if str(payload["policy_id"]) not in self.policies:
                raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
            event = self._append_review_policy_event_locked(
                str(payload["policy_id"]),
                payload,
            )
            return deepcopy(event)

    async def list_review_policy_events(self, policy_id: str) -> list[dict[str, Any]]:
        events = [event for event in self.policy_events.values() if event["policy_id"] == policy_id]
        events.sort(key=lambda item: (item["created_at"], item["id"]))
        return deepcopy(events)

    async def transition_review_policy(
        self,
        policy_id: str,
        *,
        action: str,
        expected_policy_sha256: str,
        expected_active_policy_id: str | None,
        validation_summary: Mapping[str, Any] | None,
        event: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        normalized_action = ReviewPolicyEventAction(action)
        if str(event.get("action") or "") != normalized_action.value:
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
        async with self._lock:
            repeated = next(
                (
                    item
                    for item in self.policy_events.values()
                    if item["idempotency_key"] == event["idempotency_key"]
                ),
                None,
            )
            if repeated:
                self._validate_review_policy_event_identity(
                    repeated,
                    policy_id,
                    normalized_action.value,
                )
                policy = self.policies.get(policy_id)
                return deepcopy(policy) if policy else None

            policy = self.policies.get(policy_id)
            if not policy:
                return None
            self._validate_review_policy_sha(policy, expected_policy_sha256)
            now = _utc_now()
            if normalized_action is ReviewPolicyEventAction.VALIDATE:
                if policy["status"] not in {
                    ReviewPolicyStatus.DRAFT.value,
                    ReviewPolicyStatus.RETIRED.value,
                }:
                    raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
                policy["validation_summary"] = dict(validation_summary or {})
                policy["validated_at"] = now
                policy["updated_at"] = now
            else:
                self._transition_review_policy_state_locked(
                    policy,
                    action=normalized_action,
                    expected_active_policy_id=expected_active_policy_id,
                    event=event,
                    now=now,
                )
            policy_event = self._append_review_policy_event_locked(policy_id, event)
            self._append_review_policy_notification_locked(
                policy,
                normalized_action,
                policy_event,
            )
            return deepcopy(policy)

    def _transition_review_policy_state_locked(
        self,
        policy: dict[str, Any],
        *,
        action: ReviewPolicyEventAction,
        expected_active_policy_id: str | None,
        event: Mapping[str, Any],
        now: str,
    ) -> None:
        if action not in {
            ReviewPolicyEventAction.ACTIVATE,
            ReviewPolicyEventAction.RETIRE,
            ReviewPolicyEventAction.ROLLBACK,
        }:
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
        if not policy["is_default"]:
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
        active = next(
            (
                item
                for item in self.policies.values()
                if item["status"] == ReviewPolicyStatus.ACTIVE.value and item["is_default"]
            ),
            None,
        )
        active_id = str(active["id"]) if active else None
        if active_id != expected_active_policy_id:
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_ACTIVATION_CONFLICT.value)

        if action in {
            ReviewPolicyEventAction.ACTIVATE,
            ReviewPolicyEventAction.ROLLBACK,
        }:
            expected_status = (
                ReviewPolicyStatus.DRAFT
                if action is ReviewPolicyEventAction.ACTIVATE
                else ReviewPolicyStatus.RETIRED
            )
            if policy["status"] != expected_status.value or not _policy_validation_is_current(
                policy
            ):
                raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
            if active and active["id"] != policy["id"]:
                retire_key = f"{event['idempotency_key']}:retire:{active['id']}"
                repeated_retire = next(
                    (
                        item
                        for item in self.policy_events.values()
                        if item["idempotency_key"] == retire_key
                    ),
                    None,
                )
                if repeated_retire:
                    self._validate_review_policy_event_identity(
                        repeated_retire,
                        str(active["id"]),
                        ReviewPolicyEventAction.RETIRE.value,
                    )
                active["status"] = ReviewPolicyStatus.RETIRED.value
                active["retired_at"] = now
                active["updated_at"] = now
                self._append_superseded_policy_event_locked(active, target=policy, event=event)
            policy["status"] = ReviewPolicyStatus.ACTIVE.value
            policy["activated_at"] = now
            policy["retired_at"] = None
            policy["updated_at"] = now
            return

        if policy["status"] not in {
            ReviewPolicyStatus.DRAFT.value,
            ReviewPolicyStatus.ACTIVE.value,
        }:
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
        policy["status"] = ReviewPolicyStatus.RETIRED.value
        policy["retired_at"] = now
        policy["updated_at"] = now

    def _append_superseded_policy_event_locked(
        self,
        retired: Mapping[str, Any],
        *,
        target: Mapping[str, Any],
        event: Mapping[str, Any],
    ) -> None:
        payload = {
            **dict(event),
            "action": ReviewPolicyEventAction.RETIRE.value,
            "base_version": str(retired["version"]),
            "diff": {
                "redacted": True,
                "superseded_by_policy_sha256": str(target["policy_sha256"]),
            },
            "idempotency_key": f"{event['idempotency_key']}:retire:{retired['id']}",
        }
        self._append_review_policy_event_locked(str(retired["id"]), payload)

    def _append_review_policy_event_locked(
        self,
        policy_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        existing = next(
            (
                event
                for event in self.policy_events.values()
                if event["idempotency_key"] == payload["idempotency_key"]
            ),
            None,
        )
        if existing:
            self._validate_review_policy_event_identity(
                existing,
                policy_id,
                str(payload["action"]),
            )
            return existing
        event = {
            "id": str(payload.get("id") or new_domain_id("policy_event")),
            "policy_id": policy_id,
            "action": str(payload["action"]),
            "actor_user_id": payload.get("actor_user_id"),
            "actor_nickname": str(payload.get("actor_nickname") or ""),
            "reason": str(payload.get("reason") or ""),
            "request_id": str(payload["request_id"]),
            "base_version": str(payload.get("base_version") or ""),
            "diff": deepcopy(dict(payload.get("diff") or {})),
            "idempotency_key": str(payload["idempotency_key"]),
            "created_at": _utc_now(),
        }
        self.policy_events[event["id"]] = event
        return event

    def _append_review_policy_notification_locked(
        self,
        policy: Mapping[str, Any],
        action: ReviewPolicyEventAction,
        policy_event: Mapping[str, Any],
    ) -> None:
        event_type = {
            ReviewPolicyEventAction.ACTIVATE: "review_policy_activated",
            ReviewPolicyEventAction.RETIRE: "review_policy_retired",
            ReviewPolicyEventAction.ROLLBACK: "review_policy_rolled_back",
        }.get(action)
        if not event_type:
            return
        policy_id = str(policy["id"])
        dedupe_key = f"review-policy:{policy_id}:{policy_event['id']}"
        if any(item["dedupe_key"] == dedupe_key for item in self.outbox.values()):
            return
        now = _utc_now()
        event = {
            "id": new_domain_id("outbox"),
            "event_type": event_type,
            "aggregate_type": "review_policy",
            "aggregate_id": policy_id,
            "recipient_user_id": None,
            "payload": {
                "policy_id": policy_id,
                "version": str(policy["version"]),
                "action": action.value,
                "status": str(policy["status"]),
                "reason": str(policy_event.get("reason") or ""),
            },
            "dedupe_key": dedupe_key,
            "status": "queued",
            "attempts": 0,
            "available_at": now,
            "lease_owner": None,
            "lease_expires_at": None,
            "delivered_at": None,
            "last_error": "",
            "created_at": now,
            "updated_at": now,
        }
        self.outbox[event["id"]] = event

    @staticmethod
    def _validate_review_policy_event_identity(
        event: Mapping[str, Any],
        policy_id: str,
        action: str,
    ) -> None:
        if str(event["policy_id"]) != policy_id or str(event["action"]) != action:
            raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)

    @staticmethod
    def _validate_review_policy_sha(
        policy: Mapping[str, Any],
        expected_policy_sha256: str,
    ) -> None:
        if str(policy["policy_sha256"]) != expected_policy_sha256:
            raise ValueError(ArtifactErrorCode.REVIEW_POLICY_VERSION_CONFLICT.value)

    async def bind_artifact_policy(
        self,
        artifact_id: str,
        policy_id: str,
        *,
        review_mode: str | None = None,
    ) -> dict[str, Any] | None:
        async with self._lock:
            artifact = self.artifacts.get(artifact_id)
            if not artifact:
                return None
            if policy_id not in self.policies:
                raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
            current = artifact.get("policy_version_id")
            if current not in {None, policy_id}:
                raise ValueError(ArtifactErrorCode.ARTIFACT_POLICY_SNAPSHOT_CONFLICT.value)
            artifact["policy_version_id"] = policy_id
            if review_mode and not (artifact.get("review_coverage") or {}).get("review_mode"):
                artifact["review_coverage"] = {
                    **dict(artifact.get("review_coverage") or {}),
                    "review_mode": review_mode,
                }
            artifact["updated_at"] = _utc_now()
            return deepcopy(artifact)

    async def snapshot_active_review_policy(
        self,
        artifact_id: str,
    ) -> dict[str, Any] | None:
        async with self._lock:
            artifact = self.artifacts.get(artifact_id)
            if not artifact:
                return None
            if artifact.get("policy_version_id") is not None:
                return deepcopy(artifact)
            if artifact["review_status"] not in {
                ReviewStatus.QUARANTINED.value,
                ReviewStatus.PRECHECKING.value,
                ReviewStatus.PROCESSING_FAILED.value,
            }:
                raise ValueError(ArtifactErrorCode.ARTIFACT_POLICY_SNAPSHOT_CONFLICT.value)
            policy = next(
                (
                    item
                    for item in self.policies.values()
                    if item["status"] == ReviewPolicyStatus.ACTIVE.value and item["is_default"]
                ),
                None,
            )
            if not policy or not _policy_validation_is_current(policy):
                return deepcopy(artifact)
            artifact["policy_version_id"] = policy["id"]
            artifact["updated_at"] = _utc_now()
            return deepcopy(artifact)

    async def migrate_artifact_policy(
        self,
        artifact_id: str,
        target_policy_id: str,
        *,
        actor: Mapping[str, Any],
        reason: str,
        request_id: str,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        async with self._lock:
            existing = next(
                (
                    decision
                    for decision in self.decisions.values()
                    if decision["idempotency_key"] == idempotency_key
                ),
                None,
            )
            if existing:
                if (
                    existing["artifact_id"] != artifact_id
                    or existing["action"] != DecisionAction.POLICY_MIGRATE.value
                    or str(existing.get("policy_version_id") or "") != target_policy_id
                ):
                    raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                artifact = self.artifacts.get(artifact_id)
                return deepcopy(artifact) if artifact else None

            artifact = self.artifacts.get(artifact_id)
            if not artifact:
                return None
            if ReviewStatus(artifact["review_status"]) in TERMINAL_REVIEW_STATUSES:
                raise ValueError(ArtifactErrorCode.ARTIFACT_POLICY_MIGRATION_FORBIDDEN.value)
            target = self.policies.get(target_policy_id)
            if (
                not target
                or target["status"] != ReviewPolicyStatus.ACTIVE.value
                or not _policy_validation_is_current(target)
            ):
                raise ValueError(ArtifactErrorCode.REVIEW_POLICY_INVALID.value)
            previous_policy_id = str(artifact.get("policy_version_id") or "")
            if previous_policy_id == target_policy_id:
                raise ValueError(ArtifactErrorCode.ARTIFACT_POLICY_SNAPSHOT_CONFLICT.value)
            previous = self.policies.get(previous_policy_id)
            now_dt = datetime.now(UTC)
            now = now_dt.isoformat().replace("+00:00", "Z")
            for req in self.external_review_requests.values():
                if req["artifact_id"] == artifact_id and req["request_state"] == "active":
                    req.update(
                        {
                            "request_state": "cancelled",
                            "phase": "cancelled",
                            "terminal_status": "cancelled",
                            "terminal_reason": "policy_migrated",
                            "finished_at": now_dt,
                            "next_reconcile_at": None,
                            "updated_at": now_dt,
                        }
                    )
            for job in self.jobs.values():
                if (
                    job.get("artifact_id") == artifact_id
                    and job.get("type") in REVIEW_JOB_TYPES
                    and job.get("status") in {JobStatus.QUEUED.value, JobStatus.RUNNING.value}
                    and job.get("stage_name") != "runtime:shadow"
                ):
                    job.update(
                        {
                            "status": JobStatus.CANCELLED.value,
                            "lease_owner": None,
                            "lease_expires_at": None,
                            "completed_at": now,
                            "updated_at": now,
                        }
                    )
            migration = {
                "from_policy_version_id": previous_policy_id or None,
                "from_policy_sha256": str(previous["policy_sha256"]) if previous else "",
                "to_policy_version_id": target_policy_id,
                "to_policy_sha256": str(target["policy_sha256"]),
                "invalidates_automated_review": True,
                "request_id": request_id,
            }
            decision = {
                "id": new_domain_id("decision"),
                "artifact_id": artifact_id,
                "action": DecisionAction.POLICY_MIGRATE.value,
                "from_status": artifact["review_status"],
                "to_status": artifact["review_status"],
                "reason": reason,
                "reviewer_user_id": actor.get("id"),
                "reviewer_nickname": _actor_name(actor),
                "policy_version": target["version"],
                "policy_version_id": target_policy_id,
                "source": "admin",
                "input_run_ids": [],
                "input_fingerprints": [],
                "coverage_sha256": "",
                "metadata": {"policy_migration": deepcopy(migration)},
                "idempotency_key": idempotency_key,
                "created_at": now,
            }
            self.decisions[decision["id"]] = decision
            artifact["policy_version_id"] = target_policy_id
            artifact["review_coverage"] = {
                **dict(artifact.get("review_coverage") or {}),
                "policy_migration": migration,
            }
            artifact["automated_review_completed_at"] = None
            artifact["updated_at"] = now
            return deepcopy(artifact)

    async def update_artifact_review_coverage(
        self,
        artifact_id: str,
        coverage: Mapping[str, Any],
        *,
        automated_review_completed: bool = False,
    ) -> dict[str, Any] | None:
        artifact = self.artifacts.get(artifact_id)
        if not artifact:
            return None
        if any(
            d["artifact_id"] == artifact_id and d["action"] == "manual_approve"
            for d in self.decisions.values()
        ):
            return deepcopy(artifact)
        existing_coverage = dict(artifact.get("review_coverage") or {})
        next_coverage = dict(coverage)
        if "review_mode" not in next_coverage and "review_mode" in existing_coverage:
            next_coverage["review_mode"] = existing_coverage["review_mode"]
        artifact["review_coverage"] = next_coverage
        if automated_review_completed:
            artifact["automated_review_completed_at"] = _utc_now()
        artifact["updated_at"] = _utc_now()
        return deepcopy(artifact)

    async def replace_artifact_diffs(
        self,
        artifact_id: str,
        base_artifact_id: str | None,
        *,
        current_tree_sha256: str,
        base_tree_sha256: str | None,
        diffs: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        self._validate_memory_diff_trees(
            artifact_id,
            base_artifact_id,
            current_tree_sha256,
            base_tree_sha256,
        )
        now = _utc_now()
        saved = [
            {
                **dict(item),
                "id": str(item.get("id") or new_domain_id("diff")),
                "artifact_id": artifact_id,
                "base_artifact_id": base_artifact_id,
                "base_tree_sha256": base_tree_sha256,
                "current_tree_sha256": current_tree_sha256,
                "stats": dict(item.get("stats") or {}),
                "created_at": now,
            }
            for item in diffs
        ]
        self.diffs[artifact_id] = saved
        return deepcopy(sorted(saved, key=lambda item: item["path"]))

    async def list_artifact_diffs(self, artifact_id: str) -> list[dict[str, Any]]:
        files_by_id = {str(file["id"]): file for files in self.files.values() for file in files}
        values = []
        for item in self.diffs.get(artifact_id, []):
            base = files_by_id.get(str(item.get("base_file_id") or "")) or {}
            current = files_by_id.get(str(item.get("current_file_id") or "")) or {}
            values.append(
                {
                    **item,
                    "resolved_base_path": base.get("path"),
                    "resolved_current_path": current.get("path"),
                }
            )
        return deepcopy(sorted(values, key=lambda item: item["path"]))

    async def get_artifact_diff(self, artifact_id: str, diff_id: str) -> dict[str, Any] | None:
        item = next(
            (row for row in self.diffs.get(artifact_id, []) if str(row.get("id") or "") == diff_id),
            None,
        )
        if item is None:
            return None
        files_by_id = {str(file["id"]): file for files in self.files.values() for file in files}
        base = files_by_id.get(str(item.get("base_file_id") or "")) or {}
        current = files_by_id.get(str(item.get("current_file_id") or "")) or {}
        return deepcopy(
            {
                **item,
                "resolved_base_path": base.get("path"),
                "resolved_current_path": current.get("path"),
            }
        )

    async def replace_dependency_edges(
        self,
        artifact_id: str,
        *,
        tree_sha256: str,
        edges: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        artifact = self.artifacts.get(artifact_id)
        if not artifact:
            return []
        if artifact["tree_sha256"] != tree_sha256:
            raise ValueError(ArtifactErrorCode.DIFF_TREE_CHANGED.value)
        now = _utc_now()
        saved = [
            {
                **dict(item),
                "id": str(item.get("id") or new_domain_id("edge")),
                "artifact_id": artifact_id,
                "metadata": dict(item.get("metadata") or {}),
                "created_at": now,
            }
            for item in edges
        ]
        self.dependency_edges[artifact_id] = saved
        return deepcopy(saved)

    async def list_dependency_edges(self, artifact_id: str) -> list[dict[str, Any]]:
        file_by_id = {str(item["id"]): item for item in self.files.get(artifact_id, [])}
        values = [
            {
                **edge,
                "source_path": (file_by_id.get(str(edge["source_file_id"])) or {}).get("path"),
                "target_path": (file_by_id.get(str(edge.get("target_file_id") or "")) or {}).get(
                    "path"
                ),
            }
            for edge in self.dependency_edges.get(artifact_id, [])
        ]
        values.sort(
            key=lambda item: (
                str(item.get("source_path") or ""),
                int(item.get("line_start") or 0),
                item["id"],
            )
        )
        return deepcopy(values)

    async def replace_artifact_graph(
        self,
        artifact_id: str,
        *,
        tree_sha256: str,
        files: Sequence[Mapping[str, Any]],
        edges: Sequence[Mapping[str, Any]],
        coverage: Mapping[str, Any],
        base_artifact_id: str | None = None,
        base_tree_sha256: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        async with self._lock:
            artifact = self.artifacts.get(artifact_id)
            if not artifact:
                return [], []
            if artifact["tree_sha256"] != tree_sha256:
                raise ValueError(ArtifactErrorCode.DIFF_TREE_CHANGED.value)
            if base_artifact_id is None:
                if base_tree_sha256 is not None:
                    raise ValueError(ArtifactErrorCode.DIFF_BASE_INVALID.value)
            else:
                declared_base_id = str(artifact.get("base_artifact_id") or "") or None
                if base_artifact_id == artifact_id or base_artifact_id != declared_base_id:
                    raise ValueError(ArtifactErrorCode.DIFF_BASE_INVALID.value)
                base = self.artifacts.get(base_artifact_id)
                if (
                    base is None
                    or base["plugin_id"] != artifact["plugin_id"]
                    or base["tree_sha256"] != base_tree_sha256
                ):
                    raise ValueError(ArtifactErrorCode.DIFF_BASE_INVALID.value)
            file_by_id = {str(item["id"]): item for item in self.files.get(artifact_id, [])}
            _validate_graph_projection(files, edges, set(file_by_id))
            for item in files:
                target = file_by_id[str(item["file_id"])]
                target.update(
                    {
                        "is_entrypoint": bool(item.get("is_entrypoint")),
                        "is_reachable": bool(item.get("is_reachable")),
                        "graph_status": str(item.get("graph_status") or "not_analyzed"),
                        "scan_summary": dict(item.get("scan_summary") or {}),
                    }
                )
            now = _utc_now()
            saved_edges = [
                {
                    **dict(item),
                    "id": str(item.get("id") or new_domain_id("edge")),
                    "artifact_id": artifact_id,
                    "metadata": dict(item.get("metadata") or {}),
                    "created_at": now,
                }
                for item in edges
            ]
            self.dependency_edges[artifact_id] = saved_edges
            artifact["review_coverage"] = {
                **dict(artifact.get("review_coverage") or {}),
                "import_graph": dict(coverage),
            }
            artifact["updated_at"] = now
            updated_files = sorted(
                file_by_id.values(), key=lambda item: str(item.get("path") or "")
            )
            return deepcopy(updated_files), deepcopy(saved_edges)

    async def create_runtime_dispatch(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        async with self._lock:
            artifact = self.artifacts.get(str(payload["artifact_id"]))
            run = self.runs.get(str(payload["run_id"]))
            if (
                artifact
                and artifact["review_status"] == "approved"
                and not (
                    run and run.get("tool_name") == "runtime-shadow" and run["status"] == "running"
                )
            ):
                raise ValueError("review_already_approved")
            if not run or run["artifact_id"] != payload["artifact_id"] or run["type"] != "runtime":
                raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
            for dispatch in self.dispatches.values():
                if dispatch["run_id"] == payload["run_id"] and dispatch["status"] != "cancelled":
                    if (
                        dispatch["artifact_id"] != payload["artifact_id"]
                        or dispatch["request_sha256"] != payload["request_sha256"]
                    ):
                        raise ValueError(ArtifactErrorCode.RUNTIME_DISPATCH_CONFLICT.value)
                    return deepcopy(dispatch)
            now = _utc_now()
            dispatch = {
                "id": str(payload.get("id") or new_domain_id("dispatch")),
                "artifact_id": str(payload["artifact_id"]),
                "run_id": str(payload["run_id"]),
                "status": str(payload.get("status") or "queued"),
                "request": dict(payload.get("request") or {}),
                "request_sha256": str(payload["request_sha256"]),
                "result_key": payload.get("result_key"),
                "result_sha256": payload.get("result_sha256"),
                "runner_id": str(payload.get("runner_id") or ""),
                "image_digest": str(payload.get("image_digest") or ""),
                "lease_owner": None,
                "lease_expires_at": None,
                "attempts": int(payload.get("attempts") or 0),
                "max_attempts": int(payload.get("max_attempts") or 3),
                "collected_at": None,
                "error_code": str(payload.get("error_code") or ""),
                "error_message": str(payload.get("error_message") or ""),
                "queued_at": now,
                "started_at": None,
                "completed_at": None,
                "updated_at": now,
            }
            self.dispatches[dispatch["id"]] = dispatch
            return deepcopy(dispatch)

    async def get_runtime_dispatch(self, dispatch_id: str) -> dict[str, Any] | None:
        dispatch = self.dispatches.get(dispatch_id)
        return deepcopy(dispatch) if dispatch else None

    async def claim_runtime_dispatches(
        self,
        runner_id: str,
        limit: int,
        lease_seconds: int,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            now = datetime.now(UTC)
            candidates = []
            for dispatch in self.dispatches.values():
                expired = dispatch["status"] == "running" and (
                    not dispatch.get("lease_expires_at")
                    or _parse_time(dispatch["lease_expires_at"]) < now
                )
                if dispatch["attempts"] < dispatch["max_attempts"] and (
                    dispatch["status"] == "queued" or expired
                ):
                    candidates.append(dispatch)
            candidates.sort(key=lambda item: (item["queued_at"], item["id"]))
            claimed = candidates[:limit]
            for dispatch in claimed:
                dispatch["status"] = "running"
                dispatch["attempts"] += 1
                dispatch["runner_id"] = runner_id
                dispatch["lease_owner"] = runner_id
                dispatch["lease_expires_at"] = (now + timedelta(seconds=lease_seconds)).isoformat()
                dispatch["started_at"] = dispatch.get("started_at") or _utc_now()
                dispatch["updated_at"] = _utc_now()
            return deepcopy(claimed)

    async def renew_runtime_dispatch_lease(
        self,
        dispatch_id: str,
        runner_id: str,
        lease_seconds: int,
    ) -> bool:
        dispatch = self.dispatches.get(dispatch_id)
        if (
            not dispatch
            or dispatch["status"] != "running"
            or dispatch.get("lease_owner") != runner_id
        ):
            return False
        dispatch["lease_expires_at"] = (
            datetime.now(UTC) + timedelta(seconds=lease_seconds)
        ).isoformat()
        dispatch["updated_at"] = _utc_now()
        return True

    async def complete_runtime_dispatch(
        self,
        dispatch_id: str,
        runner_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        status = _validate_runtime_completion_payload(payload)
        dispatch = self.dispatches.get(dispatch_id)
        if (
            not dispatch
            or dispatch["status"] != "running"
            or dispatch.get("lease_owner") != runner_id
        ):
            return None
        dispatch.update(
            {
                "status": status.value,
                "result_key": payload.get("result_key"),
                "result_sha256": payload.get("result_sha256"),
                "image_digest": str(
                    payload.get("image_digest") or dispatch.get("image_digest") or ""
                ),
                "error_code": str(payload.get("error_code") or ""),
                "error_message": str(payload.get("error_message") or ""),
                "lease_owner": None,
                "lease_expires_at": None,
                "completed_at": _utc_now(),
                "updated_at": _utc_now(),
            }
        )
        return deepcopy(dispatch)

    async def expire_runtime_dispatches(self, limit: int) -> list[dict[str, Any]]:
        async with self._lock:
            now = datetime.now(UTC)
            expired = [
                dispatch
                for dispatch in self.dispatches.values()
                if dispatch["status"] == "running"
                and dispatch["attempts"] >= dispatch["max_attempts"]
                and dispatch.get("lease_expires_at")
                and _parse_time(dispatch["lease_expires_at"]) < now
            ]
            expired.sort(key=lambda item: (item["lease_expires_at"], item["id"]))
            for dispatch in expired[:limit]:
                dispatch.update(
                    {
                        "status": "timed_out",
                        "error_code": "runtime_dispatch_timeout",
                        "error_message": "Runtime runner exhausted all lease attempts",
                        "lease_owner": None,
                        "lease_expires_at": None,
                        "completed_at": _utc_now(),
                        "updated_at": _utc_now(),
                    }
                )
            return deepcopy(expired[:limit])

    async def cancel_runtime_dispatch(
        self,
        dispatch_id: str,
        *,
        error_code: str,
        error_message: str,
    ) -> dict[str, Any] | None:
        async with self._lock:
            dispatch = self.dispatches.get(dispatch_id)
            if not dispatch or dispatch["status"] not in {"queued", "running"}:
                return None
            dispatch.update(
                {
                    "status": "cancelled",
                    "error_code": error_code,
                    "error_message": error_message,
                    "lease_owner": None,
                    "lease_expires_at": None,
                    "completed_at": _utc_now(),
                    "updated_at": _utc_now(),
                }
            )
            return deepcopy(dispatch)

    async def collect_runtime_dispatch(
        self,
        dispatch_id: str,
        run_payload: Mapping[str, Any] | None = None,
        findings: Sequence[Mapping[str, Any]] = (),
        sbom_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        async with self._lock:
            dispatch = self.dispatches.get(dispatch_id)
            if (
                not dispatch
                or dispatch.get("collected_at")
                or dispatch["status"] not in {"succeeded", "failed", "timed_out", "cancelled"}
            ):
                return None
            if run_payload is not None:
                status = str(run_payload["status"])
                if status not in {"succeeded", "failed", "timed_out", "cancelled"}:
                    raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
                run = self.runs.get(str(dispatch["run_id"]))
                if (
                    not run
                    or run["type"] != "runtime"
                    or run["status"] not in {"queued", "running"}
                ):
                    raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
                run.update(
                    {
                        "status": status,
                        "summary": str(run_payload.get("summary") or ""),
                        "raw_result": dict(run_payload.get("raw_result") or {}),
                        "raw_result_key": run_payload.get("raw_result_key"),
                        "error_code": str(run_payload.get("error_code") or ""),
                        "output_sha256": str(
                            run_payload.get("output_sha256") or run.get("output_sha256") or ""
                        ),
                        "coverage": dict(run_payload.get("coverage") or {}),
                        "container_image_digest": str(
                            run_payload.get("container_image_digest")
                            or run.get("container_image_digest")
                            or ""
                        ),
                        "dependency_snapshot_sha256": str(
                            run_payload.get("dependency_snapshot_sha256")
                            or run.get("dependency_snapshot_sha256")
                            or ""
                        ),
                        "worker_id": str(
                            run_payload.get("worker_id") or run.get("worker_id") or ""
                        ),
                        "completed_at": _utc_now(),
                    }
                )
                if findings:
                    await self.replace_findings(
                        str(dispatch["artifact_id"]),
                        str(dispatch["run_id"]),
                        findings,
                    )
                if sbom_payload is not None:
                    if str(sbom_payload.get("artifact_id") or "") != str(
                        dispatch["artifact_id"]
                    ) or str(sbom_payload.get("run_id") or "") != str(dispatch["run_id"]):
                        raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
                    await self.create_artifact_sbom(sbom_payload)
            dispatch["collected_at"] = _utc_now()
            dispatch["updated_at"] = _utc_now()
            return deepcopy(dispatch)

    async def create_review_comment(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        async with self._lock:
            artifact = self.artifacts.get(str(payload["artifact_id"]))
            if artifact is None:
                raise ValueError(ArtifactErrorCode.COMMENT_LINE_INVALID.value)
            file_artifact_id = str(payload["artifact_id"])
            if str(payload.get("side") or "") == "base":
                file_artifact_id = str(artifact.get("base_artifact_id") or "")
            if payload.get("file_id") and not any(
                file["id"] == payload["file_id"] for file in self.files.get(file_artifact_id, [])
            ):
                raise ValueError(ArtifactErrorCode.COMMENT_LINE_INVALID.value)
            for thread in self.review_comments.values():
                if thread["idempotency_key"] == payload["idempotency_key"]:
                    create_event = next(
                        (
                            event
                            for event in self.comment_events.values()
                            if event["thread_id"] == thread["id"] and event["type"] == "create"
                        ),
                        None,
                    )
                    if not _same_comment_creation(thread, create_event, payload):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    return deepcopy(thread)
            if ReviewStatus(str(artifact["review_status"])) in TERMINAL_REVIEW_STATUSES:
                raise ValueError(ArtifactErrorCode.COMMENT_THREAD_LOCKED.value)
            now = _utc_now()
            thread = {
                "id": str(payload.get("id") or new_domain_id("comment")),
                "artifact_id": str(payload["artifact_id"]),
                "source_thread_id": payload.get("source_thread_id"),
                "file_id": payload.get("file_id"),
                "file_path": str(payload["file_path"]),
                "file_sha256": str(payload["file_sha256"]),
                "side": str(payload["side"]),
                "line_start": int(payload["line_start"]),
                "line_end": int(payload["line_end"]),
                "body": str(payload["body"]),
                "reviewer_user_id": payload.get("reviewer_user_id"),
                "reviewer_nickname": str(payload.get("reviewer_nickname") or ""),
                "reviewer_role": str(payload["reviewer_role"]),
                "resolved": False,
                "resolved_by_user_id": None,
                "resolved_by_nickname": "",
                "locked_at": None,
                "version": 1,
                "idempotency_key": str(payload["idempotency_key"]),
                "created_at": now,
                "updated_at": now,
                "resolved_at": None,
            }
            event = {
                "id": new_domain_id("comment_event"),
                "thread_id": thread["id"],
                "artifact_id": thread["artifact_id"],
                "type": "create",
                "body": thread["body"],
                "actor_user_id": thread["reviewer_user_id"],
                "actor_nickname": thread["reviewer_nickname"],
                "actor_role": thread["reviewer_role"],
                "expected_version": 0,
                "resulting_version": 1,
                "metadata": dict(payload.get("metadata") or {}),
                "idempotency_key": str(
                    payload.get("event_idempotency_key") or f"{payload['idempotency_key']}:create"
                ),
                "created_at": now,
            }
            self.review_comments[thread["id"]] = thread
            self.comment_events[event["id"]] = event
            return deepcopy(thread)

    async def append_review_comment_event(
        self,
        thread_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        event_type = ReviewCommentEventType(str(payload["type"]))
        if event_type is ReviewCommentEventType.CREATE:
            raise ValueError(ArtifactErrorCode.COMMENT_VERSION_CONFLICT.value)
        async with self._lock:
            for event in self.comment_events.values():
                if event["idempotency_key"] == payload["idempotency_key"]:
                    if not _same_comment_event(event, thread_id, payload):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    thread = self.review_comments.get(thread_id)
                    return deepcopy(thread) if thread else None
            thread = self.review_comments.get(thread_id)
            if not thread:
                return None
            artifact = self.artifacts.get(str(thread["artifact_id"]))
            if (
                artifact is None
                or ReviewStatus(str(artifact["review_status"])) in TERMINAL_REVIEW_STATUSES
                or thread.get("locked_at")
            ):
                raise ValueError(ArtifactErrorCode.COMMENT_THREAD_LOCKED.value)
            expected_version = int(payload["expected_version"])
            if int(thread["version"]) != expected_version:
                raise ValueError(ArtifactErrorCode.COMMENT_VERSION_CONFLICT.value)
            if event_type is ReviewCommentEventType.EDIT:
                thread["body"] = str(payload.get("body") or "")
            elif event_type is ReviewCommentEventType.RESOLVE:
                thread["resolved"] = True
                thread["resolved_by_user_id"] = payload.get("actor_user_id")
                thread["resolved_by_nickname"] = str(payload.get("actor_nickname") or "")
                thread["resolved_at"] = _utc_now()
            elif event_type is ReviewCommentEventType.REOPEN:
                thread["resolved"] = False
                thread["resolved_by_user_id"] = None
                thread["resolved_by_nickname"] = ""
                thread["resolved_at"] = None
            thread["version"] = expected_version + 1
            thread["updated_at"] = _utc_now()
            event = {
                **dict(payload),
                "id": str(payload.get("id") or new_domain_id("comment_event")),
                "thread_id": thread_id,
                "artifact_id": thread["artifact_id"],
                "type": event_type.value,
                "expected_version": expected_version,
                "resulting_version": thread["version"],
                "metadata": dict(payload.get("metadata") or {}),
                "created_at": _utc_now(),
            }
            self.comment_events[event["id"]] = event
            return deepcopy(thread)

    async def get_review_comment(
        self,
        artifact_id: str,
        thread_id: str,
        *,
        event_limit: int = 20,
    ) -> dict[str, Any] | None:
        thread = self.review_comments.get(thread_id)
        if not thread or thread["artifact_id"] != artifact_id:
            return None
        all_events = sorted(
            (
                deepcopy(event)
                for event in self.comment_events.values()
                if event["artifact_id"] == artifact_id and event["thread_id"] == thread_id
            ),
            key=lambda item: (item["created_at"], item["id"]),
        )
        events = all_events[-event_limit:]
        return {
            **deepcopy(thread),
            "events": events,
            "event_count": len(all_events),
            "events_truncated": len(events) < len(all_events),
        }

    async def list_review_comments(
        self,
        artifact_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
        event_limit: int = 20,
    ) -> list[dict[str, Any]]:
        events_by_thread: dict[str, list[dict[str, Any]]] = {}
        for event in sorted(
            self.comment_events.values(),
            key=lambda item: (item["created_at"], item["id"]),
        ):
            if event["artifact_id"] == artifact_id:
                events_by_thread.setdefault(event["thread_id"], []).append(deepcopy(event))
        threads = [
            {
                **deepcopy(thread),
                "events": events_by_thread.get(thread["id"], [])[-event_limit:],
                "event_count": len(events_by_thread.get(thread["id"], [])),
                "events_truncated": len(events_by_thread.get(thread["id"], [])) > event_limit,
            }
            for thread in self.review_comments.values()
            if thread["artifact_id"] == artifact_id
        ]
        threads.sort(
            key=lambda item: (
                item["file_path"],
                item["line_start"],
                item["created_at"],
                item["id"],
            )
        )
        return threads[offset : offset + limit]

    async def count_review_comments(self, artifact_id: str) -> int:
        return sum(
            1 for thread in self.review_comments.values() if thread["artifact_id"] == artifact_id
        )

    async def lock_review_comments(self, artifact_id: str) -> int:
        changed = 0
        now = _utc_now()
        for thread in self.review_comments.values():
            if thread["artifact_id"] == artifact_id and not thread.get("locked_at"):
                thread["locked_at"] = now
                thread["updated_at"] = now
                changed += 1
        return changed

    async def update_finding_state(
        self,
        finding_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        async with self._lock:
            for event in self.finding_events.values():
                if event["idempotency_key"] == payload["idempotency_key"]:
                    if not _same_finding_event_request(event, finding_id, payload):
                        raise ValueError(ArtifactErrorCode.IDEMPOTENCY_KEY_CONFLICT.value)
                    finding = self._memory_finding(finding_id)
                    return deepcopy(finding) if finding else None
            finding = self._memory_finding(finding_id)
            if not finding:
                return None
            if int(finding.get("version") or 1) != int(payload["expected_version"]):
                raise ValueError(ArtifactErrorCode.FINDING_VERSION_CONFLICT.value)
            old = deepcopy(finding)
            status = str(payload.get("status") or finding.get("status") or "open")
            FindingStatus(status)
            finding["status"] = status
            if "correlation" in payload:
                finding["correlation"] = dict(payload["correlation"])
            if "affects_current_release" in payload:
                finding["affects_current_release"] = bool(payload["affects_current_release"])
            finding["status_actor_user_id"] = payload.get("actor_user_id")
            finding["status_actor_nickname"] = str(payload.get("actor_nickname") or "")
            finding["status_updated_at"] = _utc_now()
            finding["version"] = int(finding.get("version") or 1) + 1
            event = {
                "id": str(payload.get("id") or new_domain_id("finding_event")),
                "finding_id": finding_id,
                "artifact_id": finding["artifact_id"],
                "type": _finding_event_type(old, status, bool(finding["affects_current_release"])),
                "from_status": old.get("status"),
                "to_status": status,
                "actor_user_id": payload.get("actor_user_id"),
                "actor_nickname": str(payload.get("actor_nickname") or ""),
                "actor_source": str(payload.get("actor_source") or "user"),
                "reason": str(payload.get("reason") or ""),
                "metadata": dict(payload.get("metadata") or {}),
                "idempotency_key": str(payload["idempotency_key"]),
                "created_at": _utc_now(),
            }
            self.finding_events[event["id"]] = event
            return deepcopy(finding)

    async def list_finding_events(self, artifact_id: str) -> list[dict[str, Any]]:
        values = [
            event for event in self.finding_events.values() if event["artifact_id"] == artifact_id
        ]
        values.sort(key=lambda item: (item["created_at"], item["id"]))
        return deepcopy(values)

    async def get_review_finding(self, artifact_id: str, finding_id: str) -> dict[str, Any] | None:
        finding = self._memory_finding(finding_id)
        if not finding or finding["artifact_id"] != artifact_id:
            return None
        return deepcopy(finding)

    async def create_artifact_sbom(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        run = self.runs.get(str(payload["run_id"]))
        if not run or run["artifact_id"] != payload["artifact_id"]:
            raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
        for sbom in self.sboms.values():
            if (
                sbom["artifact_id"] == payload["artifact_id"]
                and sbom["run_id"] == payload["run_id"]
                and sbom["format"] == payload["format"]
                and sbom["document_sha256"] == payload["document_sha256"]
            ):
                if sbom["object_key"] != payload["object_key"]:
                    raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
                return deepcopy(sbom)
        sbom = {
            **dict(payload),
            "id": str(payload.get("id") or new_domain_id("sbom")),
            "package_count": int(payload.get("package_count") or 0),
            "tool_version": str(payload.get("tool_version") or ""),
            "created_at": _utc_now(),
        }
        self.sboms[sbom["id"]] = sbom
        return deepcopy(sbom)

    async def list_artifact_sboms(self, artifact_id: str) -> list[dict[str, Any]]:
        values = [sbom for sbom in self.sboms.values() if sbom["artifact_id"] == artifact_id]
        values.sort(key=lambda item: (item["created_at"], item["id"]))
        return deepcopy(values)

    async def list_review_history_records(
        self,
        artifact_id: str,
        *,
        limit: int,
        after: tuple[datetime, str, str] | None,
    ) -> list[dict[str, Any]]:
        artifact = self.artifacts.get(artifact_id)
        if not artifact:
            return []
        records: list[dict[str, Any]] = [
            _history_record(
                record_id=f"{artifact_id}:submitted",
                event_type="artifact_submitted",
                occurred_at=artifact["created_at"],
                source="user",
                actor_nickname=str(
                    (artifact.get("submitted_by_snapshot") or {}).get("nickname") or ""
                ),
                actor_role="author",
                idempotency_key="",
                policy_version_id=artifact.get("policy_version_id"),
                payload={
                    "source_type": artifact.get("source_type", ""),
                    "source_ref": artifact.get("source_ref", ""),
                    "source_commit_sha": artifact.get("source_commit_sha", ""),
                },
            )
        ]
        for run in self.runs.values():
            if run["artifact_id"] != artifact_id:
                continue
            records.append(
                _history_record(
                    record_id=run["id"],
                    event_type="run",
                    occurred_at=run["created_at"],
                    source="system",
                    actor_nickname="",
                    actor_role="system",
                    idempotency_key=str(run.get("idempotency_key") or ""),
                    policy_version_id=run.get("policy_version_id"),
                    payload={
                        "run_type": run.get("type", ""),
                        "status": run.get("status", ""),
                        "attempt": run.get("attempt", 1),
                        "summary": str(run.get("summary") or "")[:2000],
                        "error_code": run.get("error_code", ""),
                        "tool_name": run.get("tool_name", ""),
                        "tool_version": run.get("tool_version", ""),
                        "ruleset_version": run.get("ruleset_version", ""),
                        "model": run.get("model", ""),
                        "coverage": deepcopy(run.get("coverage") or {}),
                    },
                )
            )
        for finding in (
            item
            for findings in self.findings.values()
            for item in findings
            if item["artifact_id"] == artifact_id
        ):
            run = self.runs.get(str(finding.get("run_id") or "")) or {}
            records.append(
                _history_record(
                    record_id=finding["id"],
                    event_type="finding",
                    occurred_at=finding["created_at"],
                    source=str(finding.get("source") or ""),
                    actor_nickname="",
                    actor_role="system",
                    idempotency_key="",
                    policy_version_id=run.get("policy_version_id"),
                    payload={
                        "finding_id": finding["id"],
                        "run_id": finding.get("run_id"),
                        "fingerprint": finding.get("fingerprint", ""),
                        "rule_id": finding.get("rule_id", ""),
                        "severity": finding.get("severity", ""),
                        "category": finding.get("category", ""),
                        "message": str(finding.get("message") or "")[:2000],
                        "file_path": finding.get("file_path", ""),
                        "line_start": finding.get("line_start"),
                        "line_end": finding.get("line_end"),
                        "status": finding.get("status", "open"),
                        "deterministic": bool(finding.get("deterministic")),
                        "affects_current_release": bool(finding.get("affects_current_release")),
                        "correlation": deepcopy(finding.get("correlation") or {}),
                    },
                )
            )
        for event in self.finding_events.values():
            if event["artifact_id"] != artifact_id:
                continue
            finding = self._memory_finding(str(event["finding_id"])) or {}
            run = self.runs.get(str(finding.get("run_id") or "")) or {}
            records.append(
                _history_record(
                    record_id=event["id"],
                    event_type="finding_event",
                    occurred_at=event["created_at"],
                    source=str(event.get("actor_source") or ""),
                    actor_nickname=str(event.get("actor_nickname") or ""),
                    actor_role="admin" if event.get("actor_source") == "user" else "system",
                    idempotency_key=str(event.get("idempotency_key") or ""),
                    policy_version_id=run.get("policy_version_id"),
                    payload={
                        "finding_id": event.get("finding_id"),
                        "event_type": event.get("type", ""),
                        "from_status": event.get("from_status"),
                        "to_status": event.get("to_status"),
                        "reason": str(event.get("reason") or "")[:2000],
                        "metadata": deepcopy(event.get("metadata") or {}),
                    },
                )
            )
        for event in self.comment_events.values():
            if event["artifact_id"] != artifact_id:
                continue
            records.append(
                _history_record(
                    record_id=event["id"],
                    event_type="comment_event",
                    occurred_at=event["created_at"],
                    source="system" if event.get("actor_role") == "system" else "user",
                    actor_nickname=str(event.get("actor_nickname") or ""),
                    actor_role=str(event.get("actor_role") or ""),
                    idempotency_key=str(event.get("idempotency_key") or ""),
                    policy_version_id=artifact.get("policy_version_id"),
                    payload={
                        "thread_id": event.get("thread_id"),
                        "event_type": event.get("type", ""),
                        "body_preview": str(event.get("body") or "")[:500],
                        "expected_version": event.get("expected_version", 0),
                        "resulting_version": event.get("resulting_version", 1),
                    },
                )
            )
        for decision in self.decisions.values():
            if decision["artifact_id"] != artifact_id:
                continue
            records.append(
                _history_record(
                    record_id=decision["id"],
                    event_type="decision",
                    occurred_at=decision["created_at"],
                    source=str(decision.get("source") or "admin"),
                    actor_nickname=str(decision.get("reviewer_nickname") or ""),
                    actor_role="admin" if decision.get("reviewer_user_id") else "system",
                    idempotency_key=str(decision.get("idempotency_key") or ""),
                    policy_version_id=decision.get("policy_version_id"),
                    payload={
                        "action": decision.get("action", ""),
                        "from_status": decision.get("from_status", ""),
                        "to_status": decision.get("to_status", ""),
                        "reason": str(decision.get("reason") or "")[:2000],
                        "policy_version": decision.get("policy_version", ""),
                        "input_run_ids": list(decision.get("input_run_ids") or []),
                        "input_fingerprints": list(decision.get("input_fingerprints") or []),
                        "coverage_sha256": decision.get("coverage_sha256", ""),
                        "metadata": deepcopy(decision.get("metadata") or {}),
                    },
                )
            )
        policy_id = str(artifact.get("policy_version_id") or "")
        for event in self.policy_events.values():
            if event["policy_id"] != policy_id:
                continue
            records.append(
                _history_record(
                    record_id=event["id"],
                    event_type="policy_event",
                    occurred_at=event["created_at"],
                    source="user",
                    actor_nickname=str(event.get("actor_nickname") or ""),
                    actor_role="core_admin",
                    idempotency_key=str(event.get("idempotency_key") or ""),
                    policy_version_id=policy_id,
                    payload={
                        "action": event.get("action", ""),
                        "reason": str(event.get("reason") or "")[:2000],
                        "request_id": event.get("request_id", ""),
                        "base_version": event.get("base_version", ""),
                    },
                )
            )
        if artifact.get("published_at"):
            records.append(
                _history_record(
                    record_id=f"{artifact_id}:published",
                    event_type="publication_published",
                    occurred_at=artifact["published_at"],
                    source="system",
                    actor_nickname="",
                    actor_role="system",
                    idempotency_key="",
                    policy_version_id=artifact.get("policy_version_id"),
                    payload={"publication_status": "published"},
                )
            )
        if artifact.get("revoked_at"):
            records.append(
                _history_record(
                    record_id=f"{artifact_id}:revoked",
                    event_type="publication_revoked",
                    occurred_at=artifact["revoked_at"],
                    source="system",
                    actor_nickname="",
                    actor_role="system",
                    idempotency_key="",
                    policy_version_id=artifact.get("policy_version_id"),
                    payload={"publication_status": "revoked"},
                )
            )
        for event in self.outbox.values():
            if (
                event.get("aggregate_type") != "artifact"
                or event.get("aggregate_id") != artifact_id
                or event.get("event_type")
                not in {"artifact_publish_failed", "artifact_revoke_failed"}
            ):
                continue
            status = (
                "publish_failed"
                if event["event_type"] == "artifact_publish_failed"
                else "revoke_failed"
            )
            payload_value = event.get("payload")
            payload: Mapping[str, Any] = payload_value if isinstance(payload_value, Mapping) else {}
            records.append(
                _history_record(
                    record_id=event["id"],
                    event_type=f"publication_{status}",
                    occurred_at=event["created_at"],
                    source="system",
                    actor_nickname="",
                    actor_role="system",
                    idempotency_key=str(event.get("dedupe_key") or ""),
                    policy_version_id=artifact.get("policy_version_id"),
                    payload={
                        key: value
                        for key, value in {
                            "publication_status": status,
                            "code": payload.get("code"),
                        }.items()
                        if value not in {None, ""}
                    },
                )
            )
        records.sort(key=_history_sort_key)
        if after is not None:
            after_key = (after[0], after[1], after[2])
            records = [item for item in records if _history_sort_key(item) > after_key]
        return deepcopy(records[:limit])

    async def get_review_history_sources(self, artifact_id: str) -> dict[str, Any]:
        artifact = self.artifacts.get(artifact_id)
        policy_id = str((artifact or {}).get("policy_version_id") or "")
        return {
            "artifact": deepcopy(artifact) if artifact else None,
            "runs": deepcopy(
                sorted(
                    (run for run in self.runs.values() if run["artifact_id"] == artifact_id),
                    key=lambda item: (item["created_at"], item["id"]),
                )
            ),
            "finding_events": await self.list_finding_events(artifact_id),
            "comment_events": deepcopy(
                sorted(
                    (
                        event
                        for event in self.comment_events.values()
                        if event["artifact_id"] == artifact_id
                    ),
                    key=lambda item: (item["created_at"], item["id"]),
                )
            ),
            "decisions": deepcopy(
                sorted(
                    (
                        decision
                        for decision in self.decisions.values()
                        if decision["artifact_id"] == artifact_id
                    ),
                    key=lambda item: (item["created_at"], item["id"]),
                )
            ),
            "policy_events": deepcopy(
                sorted(
                    (
                        event
                        for event in self.policy_events.values()
                        if event["policy_id"] == policy_id
                    ),
                    key=lambda item: (item["created_at"], item["id"]),
                )
            ),
        }

    def _validate_memory_diff_trees(
        self,
        artifact_id: str,
        base_artifact_id: str | None,
        current_tree_sha256: str,
        base_tree_sha256: str | None,
    ) -> None:
        current = self.artifacts.get(artifact_id)
        if not current or current["tree_sha256"] != current_tree_sha256:
            raise ValueError(ArtifactErrorCode.DIFF_TREE_CHANGED.value)
        if base_artifact_id is None:
            if base_tree_sha256 is not None:
                raise ValueError(ArtifactErrorCode.DIFF_BASE_INVALID.value)
            return
        base = self.artifacts.get(base_artifact_id)
        if (
            not base
            or base["plugin_id"] != current["plugin_id"]
            or base["tree_sha256"] != base_tree_sha256
        ):
            raise ValueError(ArtifactErrorCode.DIFF_BASE_INVALID.value)

    def _memory_finding(self, finding_id: str) -> dict[str, Any] | None:
        for findings in self.findings.values():
            for finding in findings:
                if finding["id"] == finding_id:
                    return finding
        return None


def _history_record(
    *,
    record_id: str,
    event_type: str,
    occurred_at: str | datetime,
    source: str,
    actor_nickname: str,
    actor_role: str,
    idempotency_key: str,
    policy_version_id: Any,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "id": str(record_id),
        "type": event_type,
        "occurred_at": occurred_at,
        "source": source,
        "actor_nickname": actor_nickname,
        "actor_role": actor_role,
        "idempotency_key": idempotency_key,
        "policy_version_id": str(policy_version_id or "") or None,
        "payload": dict(payload),
    }


def _history_sort_key(item: Mapping[str, Any]) -> tuple[datetime, str, str]:
    return (
        _parse_time(item["occurred_at"]),
        str(item["type"]),
        str(item["id"]),
    )


def _finding_event_type(
    current: Mapping[str, Any],
    target_status: str,
    affects_current_release: bool,
) -> str:
    if str(current.get("status") or "") != target_status:
        return "status_changed"
    if not bool(current.get("affects_current_release")) and affects_current_release:
        return "current_release_linked"
    return "correlation_changed"


def _validate_graph_projection(
    files: Sequence[Mapping[str, Any]],
    edges: Sequence[Mapping[str, Any]],
    registered_file_ids: set[str],
) -> None:
    file_ids = [str(item.get("file_id") or "") for item in files]
    if len(file_ids) != len(set(file_ids)) or set(file_ids) != registered_file_ids:
        raise ValueError(ArtifactErrorCode.IMPORT_GRAPH_INCOMPLETE.value)
    valid_statuses = {"complete", "incomplete", "not_analyzed", "not_applicable"}
    if any(str(item.get("graph_status") or "not_analyzed") not in valid_statuses for item in files):
        raise ValueError(ArtifactErrorCode.IMPORT_GRAPH_INCOMPLETE.value)
    edge_ids: set[str] = set()
    identities: set[tuple[str, str, str, str, int]] = set()
    for item in edges:
        source_id = str(item.get("source_file_id") or "")
        target_id = str(item.get("target_file_id") or "")
        edge_type = str(item.get("edge_type") or "")
        target_name = str(item.get("target_name") or "")
        line_start = item.get("line_start")
        confidence = item.get("confidence", 1)
        if (
            source_id not in registered_file_ids
            or (target_id and target_id not in registered_file_ids)
            or edge_type not in {"import", "from", "dynamic", "unknown"}
            or not isinstance(confidence, (int, float))
            or isinstance(confidence, bool)
            or not 0 <= float(confidence) <= 1
            or (
                line_start is not None
                and (
                    not isinstance(line_start, int)
                    or isinstance(line_start, bool)
                    or line_start < 1
                )
            )
        ):
            raise ValueError(ArtifactErrorCode.IMPORT_GRAPH_INCOMPLETE.value)
        edge_id = str(item.get("id") or "")
        if edge_id:
            if edge_id in edge_ids:
                raise ValueError(ArtifactErrorCode.IMPORT_GRAPH_INCOMPLETE.value)
            edge_ids.add(edge_id)
        identity = (source_id, target_id, target_name, edge_type, int(line_start or 0))
        if identity in identities:
            raise ValueError(ArtifactErrorCode.IMPORT_GRAPH_INCOMPLETE.value)
        identities.add(identity)


def _policy_validation_is_current(policy: Mapping[str, Any]) -> bool:
    summary = dict(policy["validation_summary"] or {})
    return (
        bool(policy["validated_at"])
        and summary.get("valid") is True
        and str(summary.get("policy_sha256") or "") == str(policy["policy_sha256"])
    )


def _same_comment_creation(
    existing: Mapping[str, Any],
    event: Mapping[str, Any] | None,
    payload: Mapping[str, Any],
) -> bool:
    if event is None:
        return False
    return (
        str(existing.get("artifact_id") or "") == str(payload.get("artifact_id") or "")
        and (str(existing.get("source_thread_id") or "") or None)
        == (str(payload.get("source_thread_id") or "") or None)
        and (str(existing.get("file_id") or "") or None)
        == (str(payload.get("file_id") or "") or None)
        and str(existing.get("file_path") or "") == str(payload.get("file_path") or "")
        and str(existing.get("file_sha256") or "") == str(payload.get("file_sha256") or "")
        and str(existing.get("side") or "") == str(payload.get("side") or "")
        and int(existing.get("line_start") or 0) == int(payload.get("line_start") or 0)
        and int(existing.get("line_end") or 0) == int(payload.get("line_end") or 0)
        and str(existing.get("body") or "") == str(payload.get("body") or "")
        and (str(existing.get("reviewer_user_id") or "") or None)
        == (str(payload.get("reviewer_user_id") or "") or None)
        and str(existing.get("reviewer_role") or "") == str(payload.get("reviewer_role") or "")
        and dict(event.get("metadata") or {}) == dict(payload.get("metadata") or {})
    )


def _same_comment_event(
    existing: Mapping[str, Any],
    thread_id: str,
    payload: Mapping[str, Any],
) -> bool:
    return (
        str(existing.get("thread_id") or "") == thread_id
        and str(existing.get("type") or "") == str(payload.get("type") or "")
        and str(existing.get("body") or "") == str(payload.get("body") or "")
        and (str(existing.get("actor_user_id") or "") or None)
        == (str(payload.get("actor_user_id") or "") or None)
        and str(existing.get("actor_role") or "") == str(payload.get("actor_role") or "")
        and int(existing.get("expected_version") or 0) == int(payload.get("expected_version") or 0)
        and dict(existing.get("metadata") or {}) == dict(payload.get("metadata") or {})
    )


def _same_finding_event_request(
    existing: Mapping[str, Any],
    finding_id: str,
    payload: Mapping[str, Any],
) -> bool:
    if str(existing.get("finding_id") or "") != finding_id:
        return False
    requested_metadata = dict(payload.get("metadata") or {})
    request_fingerprint = str(requested_metadata.get("request_fingerprint") or "")
    if not request_fingerprint:
        return True
    existing_metadata = dict(existing.get("metadata") or {})
    return str(existing_metadata.get("request_fingerprint") or "") == request_fingerprint


def _actor_name(actor: Mapping[str, Any]) -> str:
    for key in ("nickname", "github_name", "github_login", "username", "id"):
        value = str(actor.get(key) or "").strip()
        if value:
            return value[:120]
    return "core_admin"


def _record(row: Mapping[str, Any] | asyncpg.Record) -> dict[str, Any]:
    return {str(key): _serialize(value) for key, value in dict(row).items()}


def _require_record(row: asyncpg.Record | None) -> asyncpg.Record:
    if row is None:
        raise RuntimeError("expected a PostgreSQL row")
    return row


def _validate_runtime_completion_payload(
    payload: Mapping[str, Any],
) -> RuntimeDispatchStatus:
    try:
        status = RuntimeDispatchStatus(str(payload["status"]))
    except (KeyError, ValueError) as exc:
        raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value) from exc
    if status not in {
        RuntimeDispatchStatus.SUCCEEDED,
        RuntimeDispatchStatus.FAILED,
        RuntimeDispatchStatus.TIMED_OUT,
        RuntimeDispatchStatus.CANCELLED,
    }:
        raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
    result_key = str(payload.get("result_key") or "")
    result_sha256 = str(payload.get("result_sha256") or "")
    if bool(result_key) != bool(result_sha256):
        raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
    if result_sha256 and (
        len(result_sha256) != 64
        or any(character not in "0123456789abcdef" for character in result_sha256)
    ):
        raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
    if status == RuntimeDispatchStatus.SUCCEEDED and not result_key:
        raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
    error_code = str(payload.get("error_code") or "")
    error_message = " ".join(str(payload.get("error_message") or "").split())
    if len(error_code) > 96 or len(error_message) > 500:
        raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
    if status == RuntimeDispatchStatus.SUCCEEDED and (error_code or error_message):
        raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
    if status in {RuntimeDispatchStatus.FAILED, RuntimeDispatchStatus.TIMED_OUT} and not error_code:
        raise ValueError(ArtifactErrorCode.RUNTIME_RESULT_INVALID.value)
    return status


def _serialize(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, list):
        return [_serialize(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _serialize(item) for key, item in value.items()}
    return value


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _parse_time(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _as_datetime(value: Any) -> datetime | None:
    if value in {None, ""}:
        return None
    return _parse_time(value)
