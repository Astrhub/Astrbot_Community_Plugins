from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

import asyncpg
from asyncpg.pool import PoolConnectionProxy

from ..cdn import CdnPublicationError
from ..github_app_recheck import store_call
from .archive import PRECHECK_RULESET_VERSION
from .models import (
    ExternalReviewPhase,
    ExternalReviewRequestState,
    ExternalReviewTerminalStatus,
    JobStatus,
    JobType,
    PublicationStatus,
    ReviewRunStatus,
    ReviewRunType,
    ReviewStatus,
    RuntimeDispatchStatus,
    new_domain_id,
)
from .policy import parse_review_policy, policy_is_external_compatible
from .publication import approved_publish_payload, cdn_binding_is_stale

ConnectionLike = asyncpg.Connection | PoolConnectionProxy

if TYPE_CHECKING:
    from ..store import InMemoryMarketStore

    class _PgManualReviewHost(Protocol):
        def _pool(self) -> asyncpg.Pool:
            raise NotImplementedError

    class _InMemoryReviewHost(Protocol):
        _lock: asyncio.Lock
        artifacts: dict[str, _MemoryRecord]
        decisions: dict[str, _MemoryRecord]
        external_review_requests: dict[str, _MemoryRecord]
        jobs: dict[str, _MemoryRecord]
        dispatches: dict[str, _MemoryRecord]
        runs: dict[str, _MemoryRecord]
        policies: dict[str, _MemoryRecord]
        files: dict[str, list[_MemoryRecord]]
        review_comments: dict[str, _MemoryRecord]
        store: InMemoryMarketStore | None


_MemoryRecord = dict[str, object]


def _as_mapping(value: object) -> Mapping[str, object]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise TypeError("expected_mapping")
    return value


CDN_WITHDRAWAL_MESSAGE = "CDN 已关闭或授权已变化"
REVIEWABLE = frozenset(
    {
        ReviewStatus.SCANNING.value,
        ReviewStatus.PENDING_REVIEW.value,
        ReviewStatus.PROCESSING_FAILED.value,
    }
)
REVIEW_JOB_TYPES = frozenset(
    {
        JobType.PRECHECK.value,
        JobType.STATIC_SCAN.value,
        JobType.DIFF_GRAPH.value,
        JobType.CLAMAV_SCAN.value,
        JobType.YARA_SCAN.value,
        JobType.RUNTIME_DISPATCH.value,
        JobType.RUNTIME_COLLECT.value,
        JobType.DEPENDENCY_SCAN.value,
        JobType.CATEGORY.value,
        JobType.LLM_PACKAGE.value,
        JobType.LLM_FILE.value,
        JobType.LLM_SUMMARY.value,
        JobType.ROUTE_REVIEW.value,
        JobType.EXTERNAL_REVIEW_DISPATCH.value,
        JobType.EXTERNAL_REVIEW_RECONCILE.value,
    }
)


def request_digest(action: str, actor: Mapping[str, object], reason: str, sha256: str) -> str:
    value = [action, str(actor.get("id") or ""), reason, sha256]
    return hashlib.sha256(json.dumps(value, ensure_ascii=True).encode()).hexdigest()


async def _pg_has_collaborator_grant(
    connection: ConnectionLike, artifact: Mapping[str, object], actor: Mapping[str, object]
) -> bool:
    if not actor.get("id"):
        return False
    owner_id = str(artifact.get("owner_user_id") or "")
    plugin_id = str(artifact.get("plugin_id") or "")
    if not owner_id or not plugin_id:
        return False
    return bool(
        await connection.fetchval(
            """SELECT true FROM plugin_management_grants g
                WHERE g.grantee_user_id=$1 AND g.owner_user_id=$2 AND g.status='active'
                  AND (g.scope='all_future' OR EXISTS (
                      SELECT 1 FROM plugin_management_grant_plugins gp
                       WHERE gp.grant_id=g.id AND gp.plugin_id=$3))
                LIMIT 1""",
            str(actor["id"]),
            owner_id,
            plugin_id,
        )
    )


async def _has_collaborator_grant(
    store: object | None, artifact: Mapping[str, object], actor: Mapping[str, object]
) -> bool:
    if store is None or actor.get("role") == "core_admin" or not actor.get("id"):
        return False
    owner_id = str(artifact.get("owner_user_id") or "")
    plugin_id = str(artifact.get("plugin_id") or "")
    if not owner_id or not plugin_id:
        return False
    grant = await store_call(
        store,
        "find_active_plugin_management_grant",
        str(actor["id"]),
        owner_user_id=owner_id,
        plugin_id=plugin_id,
    )
    return grant is not None


def validate_action(
    artifact: Mapping[str, object],
    action: str,
    actor: Mapping[str, object],
    reason: str,
    sha256: str,
    confirmed: bool,
    *,
    collaborator_grant: bool = False,
) -> None:
    if actor.get("role") not in {"admin", "core_admin"}:
        raise ValueError("review_admin_required")
    if action not in {"comment", "manual_approve", "retry_review"}:
        raise ValueError("review_action_invalid")
    if not reason.strip() or len(reason) > 10000:
        raise ValueError("review_reason_required")
    if sha256 != artifact.get("archive_sha256"):
        raise ValueError("artifact_identity_changed")
    if action == "comment":
        return
    if (
        artifact.get("review_status") not in REVIEWABLE
        or artifact.get("publication_status") != PublicationStatus.UNPUBLISHED.value
    ):
        raise ValueError("artifact_not_reviewable")
    if not confirmed:
        raise ValueError("review_confirmation_required")
    if action == "manual_approve" and actor.get("role") != "core_admin" and collaborator_grant:
        raise ValueError("self_approval_forbidden")


def decision_metadata(
    artifact: Mapping[str, object], runs: Sequence[Mapping[str, object]], digest: str
) -> dict[str, object]:
    return {
        "request_sha256": digest,
        "archive_sha256": artifact["archive_sha256"],
        "review_coverage": deepcopy(artifact.get("review_coverage") or {}),
        "scan_snapshot": [
            {key: run.get(key) for key in ("id", "type", "status", "error_code")}
            for run in runs
            if run.get("tool_name") != "runtime-shadow"
        ],
    }


def approval_notification(
    artifact: Mapping[str, object], decision_id: str, reason: str
) -> dict[str, object]:
    return {
        "id": new_domain_id("outbox"),
        "event_type": "artifact_approved",
        "aggregate_type": "artifact",
        "aggregate_id": artifact["id"],
        "recipient_user_id": artifact.get("submitted_by") or artifact.get("owner_user_id"),
        "payload": {"artifact_id": artifact["id"], "decision_id": decision_id, "reason": reason},
        "dedupe_key": f"manual-approved:{decision_id}",
    }


def _validate_retry_policy(policy_row: Mapping[str, object] | None) -> None:
    if policy_row is None:
        raise ValueError("review_policy_unavailable")
    try:
        policy_payload = policy_row.get("policy")
        if not isinstance(policy_payload, Mapping):
            raise TypeError("review_policy_not_mapping")
        parsed = parse_review_policy(policy_payload)
    except Exception as exc:
        raise ValueError("review_policy_invalid") from exc
    compatible, _ = policy_is_external_compatible(parsed)
    if not compatible:
        raise ValueError("artifact_policy_incompatible")


def _retry_needs_precheck(
    artifact: Mapping[str, object],
    runs: Sequence[Mapping[str, object]],
    *,
    has_files: bool,
) -> bool:
    if not str(artifact.get("tree_sha256") or "") or not has_files:
        return True
    succeeded_prechecks = [
        run
        for run in runs
        if run.get("type") == ReviewRunType.PRECHECK.value
        and run.get("status") == ReviewRunStatus.SUCCEEDED.value
    ]
    if not succeeded_prechecks:
        return True
    latest_precheck = succeeded_prechecks[-1]
    if _as_mapping(latest_precheck.get("raw_result")).get("runtime_selection"):
        # A new manual attempt must bind the current probe image and release index.
        return True
    if str(latest_precheck.get("ruleset_version") or "") != PRECHECK_RULESET_VERSION:
        return True
    if str(latest_precheck.get("policy_version_id") or "") != str(
        artifact.get("policy_version_id") or ""
    ):
        return True
    return False


def _retry_diff_job_payload(
    artifact: Mapping[str, object], policy_version_id: str
) -> dict[str, object]:
    from .diff import DIFF_TOOL_VERSION
    from .stages.diff_graph import diff_job_input_sha256

    return {
        "stage": "diff",
        "tool_version": DIFF_TOOL_VERSION,
        "input_sha256": diff_job_input_sha256(artifact, policy_version_id),
    }


class PgManualReviewMixin:
    async def review_action(
        self: _PgManualReviewHost,
        artifact_id: str,
        *,
        action: str,
        actor: Mapping[str, object],
        reason: str,
        archive_sha256: str,
        confirmed: bool,
        idempotency_key: str,
    ) -> dict[str, object] | None:
        digest = request_digest(action, actor, reason, archive_sha256)
        async with self._pool().acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """SELECT a.*, p.owner_user_id, p.repo_external_id, p.hosting_mode,
                         COALESCE(p.metadata->'cdn_enabled', 'true'::jsonb) = 'true'::jsonb AS cdn_enabled,
                         COALESCE((p.metadata->>'cdn_generation')::integer, 0) AS cdn_generation
                         FROM plugin_artifacts a JOIN market_plugins p ON p.id = a.plugin_id
                        WHERE a.id = $1 FOR UPDATE OF a, p""",
                    artifact_id,
                )
                if row is None:
                    return None
                existing = await connection.fetchrow(
                    "SELECT * FROM review_decisions WHERE idempotency_key = $1",
                    idempotency_key,
                )
                if existing:
                    if (
                        existing["artifact_id"] != artifact_id
                        or _as_mapping(existing.get("metadata")).get("request_sha256") != digest
                    ):
                        raise ValueError("idempotency_key_conflict")
                    return dict(row)
                collaborator_grant = (
                    action == "manual_approve"
                    and actor.get("role") != "core_admin"
                    and await _pg_has_collaborator_grant(connection, row, actor)
                )
                validate_action(
                    row,
                    action,
                    actor,
                    reason,
                    archive_sha256,
                    confirmed,
                    collaborator_grant=collaborator_grant,
                )
                if action == "manual_approve" and cdn_binding_is_stale(row):
                    withdrawn = await getattr(self, "_withdraw_artifact_in_connection")(
                        connection,
                        artifact_id,
                        reason=reason,
                        reviewer=actor,
                        idempotency_key=idempotency_key,
                        audit_action="manual_approve",
                        cancel_code=CdnPublicationError.code,
                        cancel_message=CDN_WITHDRAWAL_MESSAGE,
                        metadata={"request_sha256": digest},
                    )
                    if withdrawn is None:
                        raise ValueError("artifact_not_found")
                    return dict(withdrawn)
                payload = approved_publish_payload(row) if action == "manual_approve" else {}
                if action == "manual_approve":
                    check_version_slot = getattr(self, "_check_version_slot")
                    await check_version_slot(connection, row)
                active_external = await connection.fetchrow(
                    """SELECT request_id FROM external_review_requests
                        WHERE artifact_id = $1 AND request_state = 'active'
                        FOR UPDATE""",
                    artifact_id,
                )
                if action == "retry_review" and active_external is not None:
                    raise ValueError("external_review_active")
                jobs = await connection.fetch(
                    "SELECT * FROM artifact_jobs WHERE artifact_id = $1 "
                    "AND stage_name IS DISTINCT FROM 'runtime:shadow' FOR UPDATE",
                    artifact_id,
                )
                dispatches = await connection.fetch(
                    """SELECT d.* FROM runtime_dispatches d JOIN review_runs r ON r.id=d.run_id
                        WHERE d.artifact_id=$1 AND r.tool_name <> 'runtime-shadow' FOR UPDATE OF d""",
                    artifact_id,
                )
                if action == "retry_review" and (
                    any(j["status"] == JobStatus.RUNNING.value for j in jobs)
                    or any(
                        d["status"]
                        in {RuntimeDispatchStatus.QUEUED.value, RuntimeDispatchStatus.RUNNING.value}
                        for d in dispatches
                    )
                ):
                    raise ValueError("review_still_running")
                runs = await connection.fetch(
                    "SELECT * FROM review_runs WHERE artifact_id = $1 AND superseded_at IS NULL ORDER BY created_at",
                    artifact_id,
                )
                needs_precheck = False
                if action == "retry_review":
                    policy_row = (
                        await connection.fetchrow(
                            "SELECT * FROM review_policies WHERE id = $1",
                            row["policy_version_id"],
                        )
                        if row["policy_version_id"]
                        else None
                    )
                    _validate_retry_policy(policy_row)
                    has_files = bool(
                        await connection.fetchval(
                            "SELECT EXISTS(SELECT 1 FROM artifact_files WHERE artifact_id = $1)",
                            artifact_id,
                        )
                    )
                    needs_precheck = _retry_needs_precheck(row, list(runs), has_files=has_files)
                target = str(row["review_status"])
                if action == "manual_approve":
                    target = ReviewStatus.APPROVED.value
                elif action == "retry_review":
                    target = (
                        ReviewStatus.PRECHECKING.value
                        if needs_precheck
                        else ReviewStatus.SCANNING.value
                    )
                metadata = {**decision_metadata(row, list(runs), digest), **payload}
                decision_id = new_domain_id("decision")
                await connection.execute(
                    """INSERT INTO review_decisions (
                        id, artifact_id, action, from_status, to_status, reason,
                        reviewer_user_id, reviewer_nickname, policy_version, idempotency_key,
                        source, policy_version_id, metadata
                    ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,
                        COALESCE((SELECT version FROM review_policies WHERE id=$9),'p1'),
                        $10,'admin',$9,$11::jsonb)""",
                    decision_id,
                    artifact_id,
                    action,
                    row["review_status"],
                    target,
                    reason,
                    actor.get("id"),
                    str(
                        actor.get("github_login")
                        or actor.get("nickname")
                        or actor.get("username")
                        or "管理员"
                    ),
                    row["policy_version_id"],
                    idempotency_key,
                    metadata,
                )
                if action == "comment":
                    return dict(row)
                await connection.execute(
                    """UPDATE artifact_jobs SET status='cancelled', lease_owner=NULL,
                        lease_expires_at=NULL, completed_at=now(), updated_at=now()
                        WHERE artifact_id=$1 AND type=ANY($2::text[]) AND status IN ('queued','running','failed')
                          AND stage_name IS DISTINCT FROM 'runtime:shadow'""",
                    artifact_id,
                    list(REVIEW_JOB_TYPES),
                )
                if action == "manual_approve":
                    await connection.execute(
                        """UPDATE external_review_requests
                              SET request_state='terminal', phase='cancelled',
                                  terminal_status='manual_decided', terminal_reason='manual_approve',
                                  finished_at=now(), next_reconcile_at=NULL, updated_at=now()
                            WHERE artifact_id=$1 AND request_state='active'""",
                        artifact_id,
                    )
                    await connection.execute(
                        """UPDATE review_runs SET status='cancelled', error_code='manual_review_completed',
                            summary='管理员已完成人工审查，取消自动检查', completed_at=now()
                            WHERE artifact_id=$1 AND status IN ('queued','running') AND tool_name <> 'runtime-shadow'""",
                        artifact_id,
                    )
                    await connection.execute(
                        """UPDATE runtime_dispatches SET status='cancelled', error_code='manual_review_completed',
                            completed_at=now(), lease_owner=NULL, lease_expires_at=NULL
                            WHERE artifact_id=$1 AND status IN ('queued','running') AND NOT EXISTS (
                                SELECT 1 FROM review_runs r WHERE r.id=runtime_dispatches.run_id AND r.tool_name='runtime-shadow'
                            )""",
                        artifact_id,
                    )
                    await connection.execute(
                        "UPDATE review_comments SET locked_at=COALESCE(locked_at,now()) WHERE artifact_id=$1",
                        artifact_id,
                    )
                else:
                    # Keep historical reports; release their dedupe keys for a new review attempt.
                    await connection.execute(
                        """UPDATE review_runs SET superseded_at=now(),
                            idempotency_key=CASE WHEN idempotency_key IS NULL THEN NULL ELSE idempotency_key || ':superseded:' || id END
                            WHERE artifact_id=$1 AND superseded_at IS NULL
                              AND ($2::boolean OR type <> 'precheck')
                              AND tool_name <> 'runtime-shadow'""",
                        artifact_id,
                        needs_precheck,
                    )
                    await connection.execute(
                        """UPDATE artifact_jobs SET superseded_at=now(),
                            idempotency_key=idempotency_key || ':superseded:' || id
                            WHERE artifact_id=$1 AND superseded_at IS NULL AND type=ANY($2::text[])
                              AND stage_name IS DISTINCT FROM 'runtime:shadow'""",
                        artifact_id,
                        list(REVIEW_JOB_TYPES),
                    )
                updated = await connection.fetchrow(
                    """UPDATE plugin_artifacts SET review_status=$2, updated_at=now(),
                        reviewed_at=CASE WHEN $2='approved' THEN now() ELSE NULL END,
                        automated_review_completed_at=CASE WHEN $2='approved' THEN automated_review_completed_at ELSE NULL END,
                        review_coverage=CASE WHEN $2='approved' THEN
                            review_coverage || jsonb_build_object('manual_approval', $3::text)
                            ELSE '{}'::jsonb END
                        WHERE id=$1 RETURNING *""",
                    artifact_id,
                    target,
                    decision_id,
                )
                if action == "manual_approve":
                    job_type = JobType.PUBLISH.value
                    job_stage_name = "publish"
                    job_payload = payload
                elif needs_precheck:
                    job_type = JobType.PRECHECK.value
                    job_stage_name = "precheck"
                    job_payload = {}
                else:
                    job_type = JobType.DIFF_GRAPH.value
                    job_stage_name = "diff"
                    job_payload = _retry_diff_job_payload(row, str(row["policy_version_id"]))
                await connection.execute(
                    """INSERT INTO artifact_jobs (id,artifact_id,type,payload,idempotency_key,policy_version_id,stage_name,max_attempts)
                        VALUES ($1,$2,$3,$4::jsonb,$5,$6,$7,5)""",
                    new_domain_id("job"),
                    artifact_id,
                    job_type,
                    job_payload,
                    f"{job_type}:{decision_id}",
                    row["policy_version_id"],
                    job_stage_name,
                )
                if action == "manual_approve":
                    event = approval_notification(row, decision_id, reason)
                    await connection.execute(
                        """INSERT INTO outbox_events (id,event_type,aggregate_type,aggregate_id,
                            recipient_user_id,payload,dedupe_key)
                            VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7)""",
                        event["id"],
                        event["event_type"],
                        event["aggregate_type"],
                        event["aggregate_id"],
                        event["recipient_user_id"],
                        event["payload"],
                        event["dedupe_key"],
                    )
                if updated is None:
                    raise RuntimeError("manual_review_update_failed")
                return dict(updated)


class InMemoryManualReviewMixin:
    async def review_action(
        self: _InMemoryReviewHost,
        artifact_id: str,
        *,
        action: str,
        actor: Mapping[str, object],
        reason: str,
        archive_sha256: str,
        confirmed: bool,
        idempotency_key: str,
    ) -> dict[str, object] | None:
        digest = request_digest(action, actor, reason, archive_sha256)
        async with self._lock:
            artifact = self.artifacts.get(artifact_id)
            if artifact is None:
                return None
            for existing in self.decisions.values():
                if existing["idempotency_key"] == idempotency_key:
                    if (
                        existing["artifact_id"] != artifact_id
                        or _as_mapping(existing.get("metadata")).get("request_sha256") != digest
                    ):
                        raise ValueError("idempotency_key_conflict")
                    return deepcopy(artifact)
            with_plugin = getattr(self, "_with_plugin")
            row = with_plugin(artifact)
            collaborator_grant = (
                action == "manual_approve"
                and actor.get("role") != "core_admin"
                and await _has_collaborator_grant(self.store, row, actor)
            )
            validate_action(
                row,
                action,
                actor,
                reason,
                archive_sha256,
                confirmed,
                collaborator_grant=collaborator_grant,
            )
            if action == "manual_approve" and cdn_binding_is_stale(row):
                withdrawn = await getattr(self, "_withdraw_artifact_in_lock")(
                    artifact_id,
                    reason=reason,
                    reviewer=actor,
                    idempotency_key=idempotency_key,
                    audit_action="manual_approve",
                    cancel_code=CdnPublicationError.code,
                    cancel_message=CDN_WITHDRAWAL_MESSAGE,
                    metadata={"request_sha256": digest},
                )
                if withdrawn is None:
                    raise ValueError("artifact_not_found")
                return withdrawn
            payload = approved_publish_payload(row) if action == "manual_approve" else {}
            if action == "manual_approve":
                check_version_slot = getattr(self, "_check_version_slot")
                check_version_slot(row)
            active_external = next(
                (
                    req
                    for req in self.external_review_requests.values()
                    if req["artifact_id"] == artifact_id
                    and req["request_state"] == ExternalReviewRequestState.ACTIVE.value
                ),
                None,
            )
            if action == "retry_review" and active_external is not None:
                raise ValueError("external_review_active")
            jobs = [
                j
                for j in self.jobs.values()
                if j.get("artifact_id") == artifact_id and j.get("stage_name") != "runtime:shadow"
            ]
            dispatches = [
                d
                for d in self.dispatches.values()
                if d["artifact_id"] == artifact_id
                and self.runs[str(d["run_id"])].get("tool_name") != "runtime-shadow"
            ]
            if action == "retry_review" and (
                any(j["status"] == JobStatus.RUNNING.value for j in jobs)
                or any(
                    d["status"]
                    in {RuntimeDispatchStatus.QUEUED.value, RuntimeDispatchStatus.RUNNING.value}
                    for d in dispatches
                )
            ):
                raise ValueError("review_still_running")
            runs = sorted(
                (
                    r
                    for r in self.runs.values()
                    if r["artifact_id"] == artifact_id
                    and not r.get("superseded_at")
                    and r.get("tool_name") != "runtime-shadow"
                ),
                key=lambda item: str(item.get("created_at") or ""),
            )
            needs_precheck = False
            if action == "retry_review":
                policy_id = str(artifact.get("policy_version_id") or "")
                policy_row = self.policies.get(policy_id) if policy_id else None
                _validate_retry_policy(policy_row)
                has_files = bool(self.files.get(artifact_id))
                needs_precheck = _retry_needs_precheck(artifact, runs, has_files=has_files)
            now_dt = datetime.now(UTC)
            now = now_dt.isoformat()
            target = str(artifact["review_status"])
            if action == "manual_approve":
                target = ReviewStatus.APPROVED.value
            elif action == "retry_review":
                target = (
                    ReviewStatus.PRECHECKING.value
                    if needs_precheck
                    else ReviewStatus.SCANNING.value
                )
            decision_id = new_domain_id("decision")
            policy_version_id = artifact.get("policy_version_id")
            policy_version = (
                self.policies.get(policy_version_id, {}).get("version", "p1")
                if isinstance(policy_version_id, str)
                else "p1"
            )
            self.decisions[decision_id] = {
                "id": decision_id,
                "artifact_id": artifact_id,
                "action": action,
                "from_status": artifact["review_status"],
                "to_status": target,
                "reason": reason,
                "reviewer_user_id": actor.get("id"),
                "reviewer_nickname": str(
                    actor.get("github_login")
                    or actor.get("nickname")
                    or actor.get("username")
                    or "管理员"
                ),
                "policy_version": policy_version,
                "policy_version_id": artifact.get("policy_version_id"),
                "source": "admin",
                "input_run_ids": [],
                "input_fingerprints": [],
                "coverage_sha256": "",
                "metadata": {**decision_metadata(row, runs, digest), **payload},
                "idempotency_key": idempotency_key,
                "created_at": now,
            }
            if action == "comment":
                return deepcopy(artifact)
            for job in jobs:
                if job["type"] not in REVIEW_JOB_TYPES:
                    continue
                if job["status"] in {
                    JobStatus.QUEUED.value,
                    JobStatus.RUNNING.value,
                    JobStatus.FAILED.value,
                }:
                    job.update(
                        status=JobStatus.CANCELLED.value,
                        lease_owner=None,
                        lease_expires_at=None,
                        completed_at=now,
                        updated_at=now,
                    )
                if action == "retry_review" and not job.get("superseded_at"):
                    job["superseded_at"] = now
                    job["idempotency_key"] = (
                        str(job["idempotency_key"]) + ":superseded:" + str(job["id"])
                    )
            if action == "manual_approve":
                for req in self.external_review_requests.values():
                    if (
                        req["artifact_id"] == artifact_id
                        and req["request_state"] == ExternalReviewRequestState.ACTIVE.value
                    ):
                        req.update(
                            request_state=ExternalReviewRequestState.TERMINAL.value,
                            phase=ExternalReviewPhase.CANCELLED.value,
                            terminal_status=ExternalReviewTerminalStatus.MANUAL_DECIDED.value,
                            terminal_reason="manual_approve",
                            finished_at=now_dt,
                            next_reconcile_at=None,
                            updated_at=now_dt,
                        )
                for run in runs:
                    if run["status"] in {
                        ReviewRunStatus.QUEUED.value,
                        ReviewRunStatus.RUNNING.value,
                    }:
                        run.update(
                            status=ReviewRunStatus.CANCELLED.value,
                            error_code="manual_review_completed",
                            summary="管理员已完成人工审查，取消自动检查",
                            completed_at=now,
                        )
                for dispatch in dispatches:
                    if dispatch["status"] in {
                        RuntimeDispatchStatus.QUEUED.value,
                        RuntimeDispatchStatus.RUNNING.value,
                    }:
                        dispatch.update(
                            status=RuntimeDispatchStatus.CANCELLED.value,
                            error_code="manual_review_completed",
                            completed_at=now,
                            lease_owner=None,
                            lease_expires_at=None,
                        )
                for thread in self.review_comments.values():
                    if thread["artifact_id"] == artifact_id:
                        thread["locked_at"] = thread.get("locked_at") or now
            else:
                for run in runs:
                    if needs_precheck or run["type"] != ReviewRunType.PRECHECK.value:
                        run["superseded_at"] = now
                        if run.get("idempotency_key"):
                            run["idempotency_key"] = (
                                str(run["idempotency_key"]) + ":superseded:" + str(run["id"])
                            )
                artifact["review_coverage"] = {}
                artifact["automated_review_completed_at"] = None
            if action == "manual_approve":
                artifact["review_coverage"] = {
                    **_as_mapping(artifact.get("review_coverage")),
                    "manual_approval": decision_id,
                }
            artifact.update(
                review_status=target,
                updated_at=now,
                reviewed_at=now if target == ReviewStatus.APPROVED.value else None,
            )
            if action == "manual_approve":
                job_type = JobType.PUBLISH.value
                job_stage_name = "publish"
                job_payload = payload
            elif needs_precheck:
                job_type = JobType.PRECHECK.value
                job_stage_name = "precheck"
                job_payload = {}
            else:
                job_type = JobType.DIFF_GRAPH.value
                job_stage_name = "diff"
                job_payload = _retry_diff_job_payload(artifact, str(artifact["policy_version_id"]))
            job_id = new_domain_id("job")
            self.jobs[job_id] = {
                "id": job_id,
                "artifact_id": artifact_id,
                "type": job_type,
                "status": JobStatus.QUEUED.value,
                "payload": job_payload,
                "attempts": 0,
                "max_attempts": 5,
                "available_at": now,
                "lease_owner": None,
                "lease_expires_at": None,
                "idempotency_key": f"{job_type}:{decision_id}",
                "policy_version_id": artifact.get("policy_version_id"),
                "run_id": None,
                "stage_name": job_stage_name,
                "last_error_code": "",
                "last_error": "",
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
            }
            if action == "manual_approve":
                outbox = getattr(self, "enqueue_outbox")
                await outbox(approval_notification(row, decision_id, reason))
            return deepcopy(artifact)
