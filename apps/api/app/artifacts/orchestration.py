from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from ..config import ExternalReviewSettings, MarketReviewSettings
from ..github_app_recheck import store_call
from .diff import DIFF_TOOL_VERSION
from .external_review import build_external_review_request_record
from .external_review_contract import MAX_ATTEMPT
from .models import JobStatus, JobType, ReviewStatus
from .policy import (
    ReviewPolicyStage,
    parse_review_policy,
    policy_is_external_compatible,
    resolve_bound_review_mode,
)
from .repository import ArtifactRepository
from .stages.diff_graph import diff_job_input_sha256

LOGGER = logging.getLogger(__name__)

ROUTING_STAGE_NAME = "routing"
ROUTING_TOOL_VERSION = "routing-v1"
_RESETTING_DECISION_ACTIONS = frozenset({"retry_review", "policy_migrate"})


class StageState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    DEGRADED = "degraded"
    FAILED = "failed"
    SKIPPED = "skipped"


TERMINAL_STAGE_STATES = frozenset(
    {
        StageState.COMPLETED,
        StageState.BLOCKED,
        StageState.DEGRADED,
        StageState.FAILED,
        StageState.SKIPPED,
    }
)


@dataclass(frozen=True, slots=True)
class StageToolSnapshot:
    version: str
    ready: bool = True
    reason: str = ""
    max_attempts: int = 3

    def __post_init__(self) -> None:
        version = " ".join(str(self.version or "").split())
        reason = " ".join(str(self.reason or "").split())[:240]
        if not version or len(version) > 160:
            raise ValueError("Stage tool version must contain 1 to 160 characters")
        if self.ready and reason:
            raise ValueError("Ready stage tools cannot have an unavailable reason")
        if not self.ready and not reason:
            raise ValueError("Unavailable stage tools require a reason")
        if self.max_attempts < 1 or self.max_attempts > 20:
            raise ValueError("Stage max_attempts must be between 1 and 20")
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "reason", reason)


@dataclass(frozen=True, slots=True)
class OrchestrationResult:
    artifact_id: str
    policy_version_id: str
    stage_states: Mapping[str, StageState]
    enqueued_job_ids: tuple[str, ...]
    recorded_run_ids: tuple[str, ...]
    route_job_id: str | None
    waiting_on: tuple[str, ...]
    blocked_reason: str = ""


class ReviewOrchestrator:
    def __init__(
        self,
        repository: ArtifactRepository,
        *,
        tool_snapshots: Mapping[ReviewPolicyStage | str, StageToolSnapshot] | None = None,
        external_review_settings: ExternalReviewSettings | None = None,
        review_settings_loader: Callable[[], Awaitable[MarketReviewSettings]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.repository = repository
        self.tool_snapshots = {
            ReviewPolicyStage(str(stage)): snapshot
            for stage, snapshot in (tool_snapshots or {}).items()
        }
        self.external_review_settings = external_review_settings
        self.review_settings_loader = review_settings_loader
        self._clock = clock or (lambda: datetime.now(UTC))

    async def _current_review_mode(self) -> str:
        loader = self.review_settings_loader
        if loader is not None:
            return (await loader()).mode
        return "external"

    async def reconcile(self, artifact_id: str) -> OrchestrationResult:
        artifact = await self.repository.get_artifact(artifact_id)
        if artifact is None:
            return _empty_result(artifact_id)
        policy_version_id = str(artifact.get("policy_version_id") or "")
        if str(artifact.get("review_status") or "") != ReviewStatus.SCANNING.value:
            return _empty_result(artifact_id, policy_version_id=policy_version_id)

        if not policy_version_id:
            LOGGER.warning("Artifact %s has no bound review policy snapshot", artifact_id)
            return _blocked_result(
                artifact_id,
                policy_version_id="",
                stage_states={"policy": StageState.BLOCKED},
                waiting_on=("review_policy_unavailable",),
                reason="review_policy_unavailable",
            )
        policy_record = await self.repository.get_review_policy(policy_version_id)
        if policy_record is None:
            LOGGER.warning(
                "Bound review policy %s for artifact %s could not be loaded",
                policy_version_id,
                artifact_id,
            )
            return _blocked_result(
                artifact_id,
                policy_version_id=policy_version_id,
                stage_states={"policy": StageState.BLOCKED},
                waiting_on=("review_policy_unavailable",),
                reason="review_policy_unavailable",
            )
        try:
            policy = parse_review_policy(policy_record.get("policy") or {})
        except Exception:
            LOGGER.warning(
                "Bound review policy %s for artifact %s is invalid",
                policy_version_id,
                artifact_id,
            )
            return _blocked_result(
                artifact_id,
                policy_version_id=policy_version_id,
                stage_states={"policy": StageState.BLOCKED},
                waiting_on=("review_policy_invalid",),
                reason="review_policy_invalid",
            )
        configured_mode = await self._current_review_mode()
        review_mode = await resolve_bound_review_mode(self.repository, artifact, configured_mode)
        if review_mode == "external":
            compatible, incompatible = policy_is_external_compatible(policy)
            if not compatible:
                LOGGER.warning(
                    "Artifact %s policy %s uses retired stages (%s); external review dispatch halted",
                    artifact_id,
                    policy_version_id,
                    ", ".join(incompatible),
                )
                return _blocked_result(
                    artifact_id,
                    policy_version_id=policy_version_id,
                    stage_states={"policy": StageState.BLOCKED},
                    waiting_on=("artifact_policy_incompatible",),
                    reason=f"artifact_policy_incompatible:{','.join(incompatible)}",
                )

        runs = await self.repository.list_review_runs(artifact_id, include_shadow=True)
        jobs = await self.repository.list_artifact_jobs(artifact_id)
        existing_job_ids = {str(job["id"]) for job in jobs}

        requests = await self.repository.list_external_review_requests(artifact_id)
        active_request = next(
            (item for item in requests if item.get("request_state") == "active"),
            None,
        )
        if active_request is not None:
            return await self._reconcile_active_external_request(
                artifact_id=artifact_id,
                policy_version_id=policy_version_id,
                active_request=active_request,
                jobs=jobs,
                existing_job_ids=existing_job_ids,
            )

        decisions = await self.repository.list_review_decisions(artifact_id)
        terminal_request = _current_terminal_request(
            requests=requests,
            decisions=decisions,
            policy_version_id=policy_version_id,
        )
        if terminal_request is not None:
            return await self._reconcile_terminal_external_request(
                artifact_id=artifact_id,
                policy_version_id=policy_version_id,
                terminal_request=terminal_request,
                jobs=jobs,
                existing_job_ids=existing_job_ids,
            )

        if review_mode == "manual":
            pending = (
                artifact
                if str(artifact.get("review_status") or "") == ReviewStatus.PENDING_REVIEW.value
                else await self.repository.transition_review_status(
                    artifact_id,
                    ReviewStatus.PENDING_REVIEW.value,
                    risk_level="none",
                )
            )
            if pending is None:
                return _blocked_result(
                    artifact_id,
                    policy_version_id=policy_version_id,
                    stage_states={"manual_review": StageState.BLOCKED},
                    waiting_on=("artifact_state_changed",),
                    reason="artifact_state_changed",
                )
            await self.repository.update_artifact_review_coverage(
                artifact_id,
                {
                    "policy_version_id": policy_version_id,
                    "review_mode": "manual",
                    "routing": {
                        "route": "manual_review",
                        "reason_codes": ["manual_review_mode"],
                    },
                },
                automated_review_completed=False,
            )
            return OrchestrationResult(
                artifact_id=artifact_id,
                policy_version_id=policy_version_id,
                stage_states=MappingProxyType(
                    {"precheck": StageState.COMPLETED, "manual_review": StageState.COMPLETED}
                ),
                enqueued_job_ids=(),
                recorded_run_ids=(),
                route_job_id=None,
                waiting_on=(),
            )

        if review_mode == "off":
            precheck_run = _latest_precheck_run(runs, policy_version_id)
            if precheck_run is None:
                return _blocked_result(
                    artifact_id,
                    policy_version_id=policy_version_id,
                    stage_states={"direct_publish": StageState.BLOCKED},
                    waiting_on=("precheck",),
                    reason="precheck_run_missing",
                )
            direct_sha = hashlib.sha256(
                f"direct-publish:{artifact_id}:{artifact.get('tree_sha256') or ''}".encode()
            ).hexdigest()
            approved = await self.repository.auto_approve_artifact(
                artifact_id,
                reason="审查模式已关闭，基础校验通过后自动上架",
                expected_archive_sha256=str(artifact["archive_sha256"]),
                expected_version=str(artifact.get("version") or ""),
                idempotency_key=f"direct-publish:{artifact_id}",
                policy_version_id=policy_version_id,
                input_run_ids=(str(precheck_run["id"]),),
                input_fingerprints=(),
                coverage_sha256=direct_sha,
                metadata={"review_mode": "off", "direct_publish": True},
                risk_level="none",
            )
            if approved is None:
                return _blocked_result(
                    artifact_id,
                    policy_version_id=policy_version_id,
                    stage_states={"direct_publish": StageState.BLOCKED},
                    waiting_on=("artifact_not_found",),
                    reason="artifact_not_found",
                )
            return OrchestrationResult(
                artifact_id=artifact_id,
                policy_version_id=policy_version_id,
                stage_states=MappingProxyType(
                    {"precheck": StageState.COMPLETED, "direct_publish": StageState.COMPLETED}
                ),
                enqueued_job_ids=(),
                recorded_run_ids=(),
                route_job_id=None,
                waiting_on=(),
            )

        diff_coverage = _current_diff_coverage(runs, artifact, policy_version_id)
        if diff_coverage is None:
            return await self._reconcile_diff(
                artifact=artifact,
                policy_version_id=policy_version_id,
                runs=runs,
                jobs=jobs,
                existing_job_ids=existing_job_ids,
            )
        return await self._register_new_external_request(
            artifact=artifact,
            policy_record=policy_record,
            policy_version_id=policy_version_id,
            runs=runs,
            diff_coverage=diff_coverage,
            requests=requests,
            existing_job_ids=existing_job_ids,
        )

    async def _reconcile_diff(
        self,
        *,
        artifact: Mapping[str, Any],
        policy_version_id: str,
        jobs: list[dict[str, Any]],
        runs: list[dict[str, Any]],
        existing_job_ids: set[str],
    ) -> OrchestrationResult:
        artifact_id = str(artifact["id"])
        diff_key = f"diff:{artifact_id}:{policy_version_id}"
        matching_job = next(
            (
                job
                for job in reversed(jobs)
                if job.get("type") == JobType.DIFF_GRAPH.value
                and str(job.get("policy_version_id") or "") == policy_version_id
                and (_job_stage_name(job) == "diff" or job.get("idempotency_key") == diff_key)
            ),
            None,
        )
        if matching_job is not None:
            status = str(matching_job.get("status") or "")
            if status in {JobStatus.QUEUED.value, JobStatus.RUNNING.value}:
                return OrchestrationResult(
                    artifact_id=artifact_id,
                    policy_version_id=policy_version_id,
                    stage_states=MappingProxyType({"diff": StageState.RUNNING}),
                    enqueued_job_ids=(),
                    recorded_run_ids=(),
                    route_job_id=None,
                    waiting_on=("diff",),
                )
            if status != JobStatus.SUCCEEDED.value:
                return OrchestrationResult(
                    artifact_id=artifact_id,
                    policy_version_id=policy_version_id,
                    stage_states=MappingProxyType({"diff": StageState.FAILED}),
                    enqueued_job_ids=(),
                    recorded_run_ids=(),
                    route_job_id=None,
                    waiting_on=("diff",),
                    blocked_reason="diff_job_failed_without_run",
                )
            has_prior_diff_run = any(
                run.get("type") == "diff"
                and run.get("status") == "succeeded"
                and run.get("policy_version_id") == policy_version_id
                for run in runs
            )
            if not has_prior_diff_run:
                return OrchestrationResult(
                    artifact_id=artifact_id,
                    policy_version_id=policy_version_id,
                    stage_states=MappingProxyType({"diff": StageState.FAILED}),
                    enqueued_job_ids=(),
                    recorded_run_ids=(),
                    route_job_id=None,
                    waiting_on=("diff",),
                    blocked_reason="diff_job_failed_without_run",
                )
            stale_job_ids = [
                str(item["id"])
                for item in jobs
                if item.get("type") == JobType.DIFF_GRAPH.value
                and str(item.get("policy_version_id") or "") == policy_version_id
                and (_job_stage_name(item) == "diff" or item.get("idempotency_key") == diff_key)
                and str(item.get("status") or "")
                not in {JobStatus.QUEUED.value, JobStatus.RUNNING.value}
            ]
            await self.repository.supersede_jobs(artifact_id, stale_job_ids)

        job = await self.repository.enqueue_job(
            {
                "artifact_id": artifact_id,
                "type": JobType.DIFF_GRAPH.value,
                "payload": {
                    "stage": "diff",
                    "tool_version": DIFF_TOOL_VERSION,
                    "input_sha256": diff_job_input_sha256(artifact, policy_version_id),
                },
                "max_attempts": 3,
                "idempotency_key": diff_key,
                "policy_version_id": policy_version_id,
                "stage_name": "diff",
            }
        )
        job_id = str(job["id"])
        enqueued = (job_id,) if job_id not in existing_job_ids else ()
        return OrchestrationResult(
            artifact_id=artifact_id,
            policy_version_id=policy_version_id,
            stage_states=MappingProxyType({"diff": StageState.RUNNING}),
            enqueued_job_ids=enqueued,
            recorded_run_ids=(),
            route_job_id=None,
            waiting_on=("diff",),
        )

    async def _reconcile_active_external_request(
        self,
        *,
        artifact_id: str,
        policy_version_id: str,
        active_request: Mapping[str, Any],
        jobs: list[dict[str, Any]],
        existing_job_ids: set[str],
    ) -> OrchestrationResult:
        request_id = str(active_request["request_id"])
        if str(active_request.get("policy_version_id") or "") != policy_version_id:
            LOGGER.warning(
                "Active external review request %s policy %s does not match artifact policy %s",
                request_id,
                active_request.get("policy_version_id"),
                policy_version_id,
            )
            return _blocked_result(
                artifact_id,
                policy_version_id=policy_version_id,
                stage_states={"diff": StageState.COMPLETED, "external_review": StageState.BLOCKED},
                waiting_on=("external_review_policy_mismatch",),
                reason="external_review_policy_mismatch",
            )

        phase = str(active_request.get("phase") or "")
        dispatch_key = f"external-dispatch:{request_id}"
        enqueued: tuple[str, ...] = ()
        if phase == "pending_dispatch":
            matching_dispatch = next(
                (
                    job
                    for job in reversed(jobs)
                    if job.get("type") == JobType.EXTERNAL_REVIEW_DISPATCH.value
                    and (
                        job.get("idempotency_key") == dispatch_key
                        or str((job.get("payload") or {}).get("request_id") or "") == request_id
                    )
                ),
                None,
            )
            if matching_dispatch is None:
                job = await self.repository.enqueue_job(
                    {
                        "artifact_id": artifact_id,
                        "type": JobType.EXTERNAL_REVIEW_DISPATCH.value,
                        "payload": {
                            "request_id": request_id,
                            "attempt": int(active_request.get("attempt") or 1),
                            "reviewer_id": str(active_request.get("reviewer_id") or ""),
                        },
                        "max_attempts": 5,
                        "idempotency_key": dispatch_key,
                        "policy_version_id": policy_version_id,
                        "stage_name": "external_review_dispatch",
                    }
                )
                job_id = str(job["id"])
                if job_id not in existing_job_ids:
                    enqueued = (job_id,)
            elif str(matching_dispatch.get("status") or "") == JobStatus.FAILED.value:
                return _blocked_result(
                    artifact_id,
                    policy_version_id=policy_version_id,
                    stage_states={
                        "diff": StageState.COMPLETED,
                        "external_review": StageState.FAILED,
                    },
                    waiting_on=("external_review",),
                    reason=str(
                        matching_dispatch.get("last_error_code")
                        or "external_review_dispatch_failed"
                    ),
                )

        return OrchestrationResult(
            artifact_id=artifact_id,
            policy_version_id=policy_version_id,
            stage_states=MappingProxyType(
                {"diff": StageState.COMPLETED, "external_review": StageState.RUNNING}
            ),
            enqueued_job_ids=enqueued,
            recorded_run_ids=(),
            route_job_id=None,
            waiting_on=("external_review",),
        )

    async def _reconcile_terminal_external_request(
        self,
        *,
        artifact_id: str,
        policy_version_id: str,
        terminal_request: Mapping[str, Any],
        jobs: list[dict[str, Any]],
        existing_job_ids: set[str],
    ) -> OrchestrationResult:
        request_id = str(terminal_request["request_id"])
        route_key = f"route:{artifact_id}:{policy_version_id}:{request_id}"
        existing_route = next(
            (
                job
                for job in reversed(jobs)
                if job.get("type") == JobType.ROUTE_REVIEW.value
                and job.get("idempotency_key") == route_key
            ),
            None,
        )
        if existing_route is None:
            route_job = await self.repository.enqueue_job(
                {
                    "artifact_id": artifact_id,
                    "type": JobType.ROUTE_REVIEW.value,
                    "payload": {
                        "stage": ROUTING_STAGE_NAME,
                        "tool_version": ROUTING_TOOL_VERSION,
                        "request_id": request_id,
                        "terminal_status": str(terminal_request.get("terminal_status") or ""),
                    },
                    "max_attempts": 3,
                    "idempotency_key": route_key,
                    "policy_version_id": policy_version_id,
                    "stage_name": ROUTING_STAGE_NAME,
                }
            )
        else:
            route_job = existing_route

        route_job_id = str(route_job["id"])
        enqueued = (route_job_id,) if route_job_id not in existing_job_ids else ()
        routing_state = (
            StageState.COMPLETED
            if route_job.get("status") == JobStatus.SUCCEEDED.value
            else StageState.RUNNING
        )
        return OrchestrationResult(
            artifact_id=artifact_id,
            policy_version_id=policy_version_id,
            stage_states=MappingProxyType(
                {
                    "diff": StageState.COMPLETED,
                    "external_review": _terminal_request_stage_state(terminal_request),
                    ROUTING_STAGE_NAME: routing_state,
                }
            ),
            enqueued_job_ids=enqueued,
            recorded_run_ids=(),
            route_job_id=route_job_id,
            waiting_on=(),
        )

    async def _register_new_external_request(
        self,
        *,
        artifact: Mapping[str, Any],
        policy_record: Mapping[str, Any],
        policy_version_id: str,
        runs: list[dict[str, Any]],
        diff_coverage: Mapping[str, Any],
        requests: list[dict[str, Any]],
        existing_job_ids: set[str],
    ) -> OrchestrationResult:
        artifact_id = str(artifact["id"])
        settings = self.external_review_settings
        if settings is None or not settings.configured:
            if settings is None:
                errors = ("external_review_not_configured",)
            else:
                errors = settings.validation_errors()
            LOGGER.warning(
                "External review is not configured for artifact %s: %s",
                artifact_id,
                ", ".join(errors),
            )
            return _blocked_result(
                artifact_id,
                policy_version_id=policy_version_id,
                stage_states={
                    "diff": StageState.COMPLETED,
                    "external_review": StageState.DEGRADED,
                },
                waiting_on=errors,
                reason=errors[0],
            )

        precheck_run = _latest_precheck_run(runs, policy_version_id)
        if precheck_run is None:
            LOGGER.warning(
                "Artifact %s has no completed precheck run for external review dispatch",
                artifact_id,
            )
            return _blocked_result(
                artifact_id,
                policy_version_id=policy_version_id,
                stage_states={
                    "diff": StageState.COMPLETED,
                    "external_review": StageState.BLOCKED,
                },
                waiting_on=("precheck_run_missing",),
                reason="precheck_run_missing",
            )

        attempt = max((int(item.get("attempt") or 0) for item in requests), default=0) + 1
        if attempt > MAX_ATTEMPT:
            return _blocked_result(
                artifact_id,
                policy_version_id=policy_version_id,
                stage_states={
                    "diff": StageState.COMPLETED,
                    "external_review": StageState.BLOCKED,
                },
                waiting_on=("external_review_max_attempts_exceeded",),
                reason="external_review_max_attempts_exceeded",
            )

        plugin = await _load_plugin_snapshot(self.repository, artifact)
        base_id = diff_coverage.get("compared_base_artifact_id")
        base_artifact = None
        if base_id and base_id == artifact.get("base_artifact_id"):
            candidate = await self.repository.get_artifact(base_id)
            if candidate and candidate.get("tree_sha256") == diff_coverage.get("base_tree_sha256"):
                base_artifact = candidate
        now = self._clock()
        request_payload = build_external_review_request_record(
            artifact=artifact,
            plugin=plugin,
            precheck_run=precheck_run,
            policy_row=policy_record,
            base_artifact=base_artifact,
            settings=settings,
            full_review_required=(
                diff_coverage.get("full_review_required") is not False
                or diff_coverage.get("complete") is not True
            ),
            attempt=attempt,
            now=now,
        )
        request_id = str(request_payload["request_id"])
        dispatch_key = f"external-dispatch:{request_id}"
        job_payload = {
            "request_id": request_id,
            "attempt": attempt,
            "reviewer_id": str(request_payload["reviewer_id"]),
            "policy_version_id": policy_version_id,
        }
        registered = await self.repository.register_external_review_dispatch(
            artifact_id=artifact_id,
            request_payload=request_payload,
            job_payload=job_payload,
            idempotency_key=dispatch_key,
        )
        job = registered.get("job") if isinstance(registered, Mapping) else None
        job_id = str((job or registered).get("id") or "") if isinstance(registered, Mapping) else ""
        enqueued = (job_id,) if job_id and job_id not in existing_job_ids else ()
        return OrchestrationResult(
            artifact_id=artifact_id,
            policy_version_id=policy_version_id,
            stage_states=MappingProxyType(
                {"diff": StageState.COMPLETED, "external_review": StageState.RUNNING}
            ),
            enqueued_job_ids=enqueued,
            recorded_run_ids=(),
            route_job_id=None,
            waiting_on=("external_review",),
        )


def review_run_type_for_job(job: Mapping[str, Any]) -> str | None:
    raw_payload = job.get("payload")
    payload = raw_payload if isinstance(raw_payload, Mapping) else {}
    job_type = str(job.get("type") or "")
    if job_type == JobType.PRECHECK.value:
        return "precheck"
    if job_type == JobType.DIFF_GRAPH.value:
        stage_name = str(payload.get("stage") or job.get("stage_name") or "")
        return ReviewPolicyStage.DIFF.value if stage_name in {"", "diff"} else None
    if job_type == JobType.ROUTE_REVIEW.value:
        return ROUTING_STAGE_NAME
    if job_type in {
        JobType.EXTERNAL_REVIEW_DISPATCH.value,
        JobType.EXTERNAL_REVIEW_RECONCILE.value,
    }:
        return None
    return None


def _empty_result(
    artifact_id: str,
    *,
    policy_version_id: str = "",
) -> OrchestrationResult:
    return OrchestrationResult(
        artifact_id=artifact_id,
        policy_version_id=policy_version_id,
        stage_states=MappingProxyType({}),
        enqueued_job_ids=(),
        recorded_run_ids=(),
        route_job_id=None,
        waiting_on=(),
    )


def _blocked_result(
    artifact_id: str,
    *,
    policy_version_id: str,
    stage_states: Mapping[str, StageState],
    waiting_on: tuple[str, ...],
    reason: str,
) -> OrchestrationResult:
    return OrchestrationResult(
        artifact_id=artifact_id,
        policy_version_id=policy_version_id,
        stage_states=MappingProxyType(dict(stage_states)),
        enqueued_job_ids=(),
        recorded_run_ids=(),
        route_job_id=None,
        waiting_on=waiting_on,
        blocked_reason=reason,
    )


def _job_stage_name(job: Mapping[str, Any]) -> str:
    raw_payload = job.get("payload")
    payload = raw_payload if isinstance(raw_payload, Mapping) else {}
    return str(payload.get("stage") or job.get("stage_name") or "")


def _current_diff_coverage(
    runs: list[dict[str, Any]],
    artifact: Mapping[str, Any],
    policy_version_id: str,
) -> Mapping[str, Any] | None:
    for run in reversed(runs):
        coverage = run.get("coverage")
        if (
            run.get("type") == "diff"
            and run.get("status") == "succeeded"
            and run.get("policy_version_id") == policy_version_id
            and run.get("tool_version") == DIFF_TOOL_VERSION
            and isinstance(coverage, Mapping)
            and coverage.get("stage_name") == "diff"
            and artifact.get("tree_sha256")
            and coverage.get("current_tree_sha256") == artifact["tree_sha256"]
            and coverage.get("requested_base_artifact_id") == artifact.get("base_artifact_id")
        ):
            return coverage
    return None


def _latest_precheck_run(
    runs: list[dict[str, Any]],
    policy_version_id: str,
) -> Mapping[str, Any] | None:
    return next(
        (
            run
            for run in reversed(runs)
            if run.get("type") == "precheck"
            and run.get("status") == "succeeded"
            and str(run.get("policy_version_id") or "") == policy_version_id
        ),
        None,
    )


async def _load_plugin_snapshot(
    repository: ArtifactRepository,
    artifact: Mapping[str, Any],
) -> dict[str, Any]:
    plugin_id = str(artifact.get("plugin_id") or "")
    store = getattr(repository, "store", None)
    if store is not None and hasattr(store, "get_plugin"):
        plugin = await store_call(store, "get_plugin", plugin_id)
        if isinstance(plugin, Mapping):
            return dict(plugin)
    listing = await repository.get_registered_plugin_metadata(plugin_id)
    return {
        "id": plugin_id,
        "name": str(artifact.get("plugin_name") or plugin_id),
        "repo": str(artifact.get("plugin_repo") or artifact.get("source_repo") or ""),
        **dict(listing or {}),
    }


def _current_terminal_request(
    *,
    requests: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
    policy_version_id: str,
) -> Mapping[str, Any] | None:
    latest_reset_at = max(
        (
            dt
            for item in decisions
            if item.get("action") in _RESETTING_DECISION_ACTIONS
            and (dt := _parse_timestamp(item.get("created_at"))) is not None
        ),
        default=None,
    )
    for item in requests:
        if item.get("request_state") != "terminal":
            continue
        if str(item.get("policy_version_id") or "") != policy_version_id:
            continue
        if latest_reset_at is not None:
            request_at = _parse_timestamp(item.get("finished_at")) or _parse_timestamp(
                item.get("created_at")
            )
            if request_at is None or request_at < latest_reset_at:
                continue
        return item
    return None


def _terminal_request_stage_state(request: Mapping[str, Any]) -> StageState:
    terminal_status = str(request.get("terminal_status") or request.get("phase") or "")
    if terminal_status == "completed":
        return StageState.COMPLETED
    if terminal_status == "degraded":
        return StageState.DEGRADED
    return StageState.FAILED


def _parse_timestamp(value: Any) -> datetime | None:
    if value in {None, ""}:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
