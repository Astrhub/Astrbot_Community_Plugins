from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from ...config import MarketReviewSettings
from ..models import JobType, ReviewStatus, TERMINAL_REVIEW_STATUSES
from ..repository import ArtifactRepository
from ..policy import (
    ReviewPolicyV1,
    parse_review_policy,
    policy_is_external_compatible,
    resolve_bound_review_mode,
)
from ..routing_evaluator import RouteKind, RoutingEvaluation, RoutingEvaluator
from .base import StageContext, StageOutcome

ROUTING_STAGE_NAME = "routing"
_TERMINAL_STATUS_VALUES = frozenset(status.value for status in TERMINAL_REVIEW_STATUSES)
_EXTERNAL_REVIEW_FAILURE_TERMINAL_CODES = frozenset(
    {"failed", "degraded", "queue_timeout", "execution_timeout", "external_review_timeout"}
)


class RoutingStage:
    job_type = JobType.ROUTE_REVIEW.value

    def __init__(
        self,
        evaluator: RoutingEvaluator | None = None,
        *,
        auto_approve_enabled: bool = False,
        review_settings_loader: Callable[[], Awaitable[MarketReviewSettings]] | None = None,
    ) -> None:
        self.evaluator = evaluator or RoutingEvaluator()
        self.auto_approve_enabled = auto_approve_enabled
        self.review_settings_loader = review_settings_loader

    async def execute(self, context: StageContext) -> StageOutcome:
        artifact_id = str(context.artifact["id"])
        latest = await context.repository.get_artifact(artifact_id)
        if latest is None:
            return StageOutcome.terminal_failure(
                "artifact_not_found",
                "Artifact disappeared before automated routing",
            )
        context = context.with_snapshots(artifact=latest)

        invalid = _validate_snapshot(context)
        if invalid is not None:
            return invalid
        review_settings_loader = self.review_settings_loader
        review_settings = (
            await review_settings_loader() if review_settings_loader is not None else None
        )
        configured_mode = str(review_settings.mode) if review_settings is not None else "external"
        review_mode = await resolve_bound_review_mode(
            context.repository, context.artifact, configured_mode
        )
        current_status = str(context.artifact.get("review_status") or "")
        if review_mode == "manual" and current_status not in _TERMINAL_STATUS_VALUES:
            if current_status == ReviewStatus.SCANNING.value:
                pending = await context.repository.transition_review_status(
                    artifact_id,
                    ReviewStatus.PENDING_REVIEW.value,
                    risk_level="none",
                )
                if pending is None:
                    return StageOutcome.terminal_failure(
                        "artifact_state_changed",
                        "Artifact could not enter manual review",
                    )
            await context.repository.update_artifact_review_coverage(
                artifact_id,
                {
                    "review_mode": "manual",
                    "routing": {
                        "route": "manual_review",
                        "reason_codes": ["manual_review_mode"],
                    },
                },
                automated_review_completed=False,
            )
            return StageOutcome.completed(
                "Manual review mode does not dispatch automated routing",
                coverage={"stage_name": ROUTING_STAGE_NAME, "review_mode": "manual"},
            )
        if review_mode == "off" and current_status not in _TERMINAL_STATUS_VALUES:
            return StageOutcome.terminal_failure(
                "review_mode_changed",
                "Off review mode must publish after precheck and cannot run routing",
            )
        effective_auto_approve = (
            bool(getattr(review_settings, "auto_approve_enabled", self.auto_approve_enabled))
            if review_settings is not None
            else self.auto_approve_enabled
        )
        recovered = await _recovered_outcome(context, self.evaluator, effective_auto_approve)
        if recovered is not None:
            return recovered

        current_status = str(context.artifact.get("review_status") or "")
        if current_status in _TERMINAL_STATUS_VALUES:
            return StageOutcome.completed(
                "Artifact already has a terminal review decision; automated routing skipped",
                coverage={
                    "stage_name": ROUTING_STAGE_NAME,
                    "skipped": True,
                    "observed_status": current_status,
                },
            )
        if current_status != ReviewStatus.SCANNING.value:
            return StageOutcome.terminal_failure(
                "artifact_not_scanning",
                "Artifact is not ready for automated routing",
            )

        active_request = await context.repository.get_active_external_review_request(artifact_id)
        if active_request is not None:
            return StageOutcome.completed(
                "External review request is still active; automated routing deferred",
                coverage={
                    "stage_name": ROUTING_STAGE_NAME,
                    "deferred": True,
                    "active_request_id": str(active_request.get("request_id") or ""),
                    "phase": str(active_request.get("phase") or ""),
                },
            )

        policy_snapshot = context.policy
        assert policy_snapshot is not None
        policy = parse_review_policy(policy_snapshot.get("policy") or {})
        runs = await context.repository.list_review_runs(artifact_id)
        findings = await context.repository.list_findings(artifact_id)
        evaluation = await _evaluate_final_route(
            context.repository,
            self.evaluator.evaluate(
                artifact=context.artifact,
                policy=policy,
                runs=runs,
                findings=findings,
                auto_approve_enabled=effective_auto_approve,
            ),
            policy,
            artifact_id=artifact_id,
            policy_id=str(context.artifact.get("policy_version_id") or ""),
        )

        run = await context.repository.create_review_run(
            {
                "artifact_id": artifact_id,
                "type": ROUTING_STAGE_NAME,
                "status": "running",
                "attempt": context.attempt,
                "tool_name": ROUTING_STAGE_NAME,
                "tool_version": str(
                    (context.job.get("payload") or {}).get("tool_version") or "routing-v1"
                ),
                "policy_version_id": context.artifact.get("policy_version_id"),
                "input_sha256": evaluation.coverage_sha256,
                "idempotency_key": f"routing-run:{context.job['id']}:attempt-{context.attempt}",
                "coverage": {
                    "stage_name": ROUTING_STAGE_NAME,
                    "auto_approve_enabled": effective_auto_approve,
                },
            }
        )
        existing = _terminal_run_outcome(run)
        if existing is not None:
            return existing

        try:
            routed, already_decided = await self._apply_route(context, evaluation)
        except (ValueError, TypeError) as exc:
            await context.repository.complete_review_run(
                str(run["id"]),
                {
                    "status": "failed",
                    "summary": "自动路由状态已变化，未应用新的决定",
                    "coverage": {
                        "outcome": "failed",
                        "complete": False,
                        "stage_name": ROUTING_STAGE_NAME,
                        "route": evaluation.kind.value,
                        "target_status": evaluation.target_status,
                        "error_code": "artifact_route_conflict",
                    },
                    "error_code": "artifact_route_conflict",
                    "raw_result": {"private_error_type": type(exc).__name__},
                },
            )
            return StageOutcome.terminal_failure(
                "artifact_route_conflict",
                "Artifact routing state changed concurrently",
            )
        if routed is None:
            return StageOutcome.terminal_failure(
                "artifact_not_found",
                "Artifact disappeared during automated routing",
            )

        coverage = _completed_coverage(evaluation)
        await context.repository.complete_review_run(
            str(run["id"]),
            {
                "status": "succeeded",
                "summary": evaluation.summary,
                "coverage": coverage,
                "input_sha256": evaluation.coverage_sha256,
                "output_sha256": evaluation.coverage_sha256,
                "raw_result": {"normalized_evaluation": dict(evaluation.coverage)},
            },
        )
        await context.repository.update_artifact_review_coverage(
            artifact_id,
            {
                "policy_version_id": context.artifact["policy_version_id"],
                "routing": dict(evaluation.coverage),
            },
            automated_review_completed=True,
        )
        if not already_decided:
            await _emit_route_status(context, routed, evaluation)
        return StageOutcome.completed(evaluation.summary, coverage=coverage)

    async def _apply_route(
        self,
        context: StageContext,
        evaluation: RoutingEvaluation,
    ) -> tuple[dict[str, Any] | None, bool]:
        artifact_id = str(context.artifact["id"])
        latest = await context.repository.get_artifact(artifact_id)
        if latest is None:
            return None, False
        if str(latest.get("review_status") or "") != ReviewStatus.SCANNING.value:
            raise ValueError("artifact_not_scanning")
        if await context.repository.get_active_external_review_request(artifact_id) is not None:
            raise ValueError("external_review_active")

        policy_id = str(latest["policy_version_id"])
        decision_key = (
            f"routing:{artifact_id}:{policy_id}:{evaluation.kind.value}:"
            f"{evaluation.coverage_sha256}"
        )
        decisions = await context.repository.list_review_decisions(artifact_id)
        if any(item.get("idempotency_key") == decision_key for item in decisions):
            return latest, True

        metadata = {"routing": dict(evaluation.coverage)}
        if evaluation.kind is RouteKind.AUTO_REJECT:
            routed = await context.repository.decide_artifact(
                artifact_id,
                action="auto_reject",
                target_status=ReviewStatus.REJECTED.value,
                reason=evaluation.summary,
                reviewer=None,
                idempotency_key=decision_key,
                policy_version_id=policy_id,
                source="policy",
                input_run_ids=evaluation.input_run_ids,
                input_fingerprints=evaluation.input_fingerprints,
                coverage_sha256=evaluation.coverage_sha256,
                metadata=metadata,
                risk_level=evaluation.risk_level,
                rejection_code=evaluation.reason_codes[0],
            )
            return routed, False
        if evaluation.kind is RouteKind.AUTO_APPROVE:
            policy_snapshot = context.policy
            assert policy_snapshot is not None
            policy = parse_review_policy(policy_snapshot.get("policy") or {})
            compatible, _ = policy_is_external_compatible(policy)
            if not compatible:
                raise ValueError("artifact_policy_incompatible")
            routed = await context.repository.auto_approve_artifact(
                artifact_id,
                reason=evaluation.summary,
                expected_archive_sha256=latest["archive_sha256"],
                expected_version=str(latest.get("version") or ""),
                idempotency_key=decision_key,
                policy_version_id=policy_id,
                input_run_ids=evaluation.input_run_ids,
                input_fingerprints=evaluation.input_fingerprints,
                coverage_sha256=evaluation.coverage_sha256,
                metadata=metadata,
                risk_level=evaluation.risk_level,
            )
            return routed, False
        routed = await context.repository.transition_review_status(
            artifact_id,
            ReviewStatus.PENDING_REVIEW.value,
            risk_level=evaluation.risk_level,
        )
        return routed, False


async def _evaluate_final_route(
    repository: ArtifactRepository,
    evaluation: RoutingEvaluation,
    policy: ReviewPolicyV1,
    *,
    artifact_id: str,
    policy_id: str,
) -> RoutingEvaluation:
    evaluation = _enforce_policy_compatibility(evaluation, policy)
    needs_external_guard = evaluation.kind is RouteKind.AUTO_APPROVE or (
        evaluation.kind is RouteKind.AUTO_REJECT and "policy_fail_closed" in evaluation.reason_codes
    )
    if needs_external_guard:
        requests = await repository.list_external_review_requests(artifact_id)
        runs = await repository.list_review_runs(artifact_id, include_shadow=True)
        evaluation = _enforce_external_terminal_guard(
            evaluation,
            requests,
            policy_id=policy_id,
            runs=runs,
        )
    return evaluation


def _enforce_policy_compatibility(
    evaluation: RoutingEvaluation,
    policy: ReviewPolicyV1,
) -> RoutingEvaluation:
    if evaluation.kind is not RouteKind.AUTO_APPROVE:
        return evaluation
    compatible, incompatible = policy_is_external_compatible(policy)
    if compatible:
        return evaluation
    reason_codes = tuple(
        dict.fromkeys(
            (
                *(
                    code
                    for code in evaluation.reason_codes
                    if code != "all_auto_approve_gates_passed"
                ),
                "artifact_policy_incompatible",
            )
        )
    )
    return _to_manual_review(
        evaluation,
        reason_codes=reason_codes,
        summary=f"候选版本策略包含已退役执行器，转为人工复核：{', '.join(incompatible)}",
        extra_audit={
            "policy_compatible": False,
            "incompatible_stages": list(incompatible),
        },
    )


def _enforce_external_terminal_guard(
    evaluation: RoutingEvaluation,
    requests: Sequence[Mapping[str, Any]],
    *,
    policy_id: str,
    runs: Sequence[Mapping[str, Any]] = (),
) -> RoutingEvaluation:
    is_auto_approve = evaluation.kind is RouteKind.AUTO_APPROVE
    is_fail_closed_degraded = (
        evaluation.kind is RouteKind.AUTO_REJECT
        and "policy_fail_closed" in evaluation.reason_codes
        and not (
            {"deterministic_finding_reject", "required_stage_blocked"}
            & set(evaluation.reason_codes)
        )
    )
    if not is_auto_approve and not is_fail_closed_degraded:
        return evaluation
    latest = _latest_terminal_external_request(requests, policy_id=policy_id)
    if latest is None:
        return evaluation
    terminal_status = str(latest.get("terminal_status") or "")
    terminal_reason = str(latest.get("terminal_reason") or "")
    if is_fail_closed_degraded:
        unstarted_queue_timeout = (
            latest.get("started_at") is None
            and (
                terminal_status == "queue_timeout"
                or (terminal_status == "failed" and terminal_reason == "queue_timeout")
            )
            and _external_checks_all_unexecuted(runs, latest)
        )
        if not unstarted_queue_timeout:
            return evaluation
    else:
        statuses = {
            terminal_status,
            terminal_reason,
            str(latest.get("phase") or ""),
        }
        if not (statuses & _EXTERNAL_REVIEW_FAILURE_TERMINAL_CODES):
            return evaluation
    reason_codes = tuple(
        dict.fromkeys(
            (
                *(
                    code
                    for code in evaluation.reason_codes
                    if code not in {"all_auto_approve_gates_passed", "policy_fail_closed"}
                ),
                "external_review_terminal_failed",
            )
        )
    )
    terminal_reason = str(
        latest.get("terminal_reason") or latest.get("terminal_status") or "failed"
    )
    return _to_manual_review(
        evaluation,
        reason_codes=reason_codes,
        summary=(
            f"外部审查请求以失败或超时终结（{terminal_reason}），"
            f"候选版本转为人工复核：{latest.get('request_id')}"
        ),
    )


def _external_checks_all_unexecuted(
    runs: Sequence[Mapping[str, Any]], request_row: Mapping[str, Any]
) -> bool:
    request_id = str(request_row.get("request_id") or "")
    if not request_id:
        return False
    prefix = f"ext:{request_id}:"
    for run in runs:
        if not str(run.get("idempotency_key") or "").startswith(prefix):
            continue
        coverage_value = run.get("coverage")
        coverage: Mapping[str, Any] = (
            {str(key): value for key, value in coverage_value.items()}
            if isinstance(coverage_value, Mapping)
            else {}
        )
        outcome = str(coverage.get("outcome") or "")
        if str(run.get("status") or "") not in {"skipped", "cancelled"} or outcome not in {
            "",
            "skipped",
        }:
            return False
    return True


def _latest_terminal_external_request(
    requests: Sequence[Mapping[str, Any]], *, policy_id: str
) -> Mapping[str, Any] | None:
    candidates = [
        item
        for item in requests
        if str(item.get("request_state") or "") == "terminal"
        and str(item.get("policy_version_id") or "") in {"", policy_id}
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda item: (
            int(item.get("attempt") or 0),
            str(item.get("finished_at") or ""),
            str(item.get("created_at") or ""),
        ),
    )


def _to_manual_review(
    evaluation: RoutingEvaluation,
    *,
    reason_codes: tuple[str, ...],
    summary: str,
    extra_audit: Mapping[str, Any] | None = None,
) -> RoutingEvaluation:
    audit = {k: v for k, v in evaluation.coverage.items() if k != "coverage_sha256"}
    audit.update(
        {
            "route": RouteKind.MANUAL_REVIEW.value,
            "target_status": ReviewStatus.PENDING_REVIEW.value,
            "reason_codes": list(reason_codes),
            "complete": False,
            **dict(extra_audit or {}),
        }
    )
    canonical = json.dumps(
        audit,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    coverage_sha256 = hashlib.sha256(canonical.encode()).hexdigest()
    coverage = {**audit, "coverage_sha256": coverage_sha256}
    return RoutingEvaluation(
        kind=RouteKind.MANUAL_REVIEW,
        target_status=ReviewStatus.PENDING_REVIEW.value,
        reason_codes=reason_codes,
        summary=summary,
        risk_level=evaluation.risk_level,
        complete=False,
        version_match=evaluation.version_match,
        input_run_ids=evaluation.input_run_ids,
        input_fingerprints=evaluation.input_fingerprints,
        coverage_sha256=coverage_sha256,
        coverage=coverage,
    )


def _validate_snapshot(context: StageContext) -> StageOutcome | None:
    if context.policy is None or not context.artifact.get("policy_version_id"):
        return StageOutcome.terminal_failure(
            "review_policy_unavailable",
            "Artifact has no available fixed review policy snapshot",
        )
    if context.job.get("policy_version_id") != context.artifact.get("policy_version_id"):
        return StageOutcome.terminal_failure(
            "artifact_policy_snapshot_conflict",
            "Routing job policy does not match the artifact snapshot",
        )
    return None


async def _recovered_outcome(
    context: StageContext,
    evaluator: RoutingEvaluator,
    auto_approve_enabled: bool,
) -> StageOutcome | None:
    status = str(context.artifact.get("review_status") or "")
    if status == ReviewStatus.SCANNING.value:
        return None
    if status not in {
        ReviewStatus.PENDING_REVIEW.value,
        ReviewStatus.APPROVED.value,
        ReviewStatus.REJECTED.value,
    }:
        return None
    policy_id = str(context.artifact.get("policy_version_id") or "")
    runs = await context.repository.list_review_runs(str(context.artifact["id"]))
    for run in reversed(runs):
        coverage_value = run.get("coverage")
        coverage: Mapping[str, Any] = (
            {str(key): value for key, value in coverage_value.items()}
            if isinstance(coverage_value, Mapping)
            else {}
        )
        if (
            run.get("type") == ROUTING_STAGE_NAME
            and run.get("status") == "succeeded"
            and str(run.get("policy_version_id") or "") == policy_id
            and str(coverage.get("target_status") or "") == status
        ):
            recovered_coverage: Mapping[str, Any] = {
                **dict(coverage),
                "recovered": True,
            }
            return StageOutcome.completed(
                "Automated routing side effects were already applied",
                coverage=recovered_coverage,
            )
    policy_snapshot = context.policy
    assert policy_snapshot is not None
    policy = parse_review_policy(policy_snapshot.get("policy") or {})
    findings = await context.repository.list_findings(str(context.artifact["id"]))
    job_run_prefix = f"routing-run:{context.job['id']}:"
    original_gate = next(
        (
            (run.get("coverage") or {}).get("auto_approve_enabled", True)
            for run in reversed(runs)
            if run.get("status") == "running"
            and str(run.get("idempotency_key") or "").startswith(job_run_prefix)
        ),
        auto_approve_enabled,
    )
    evaluation = await _evaluate_final_route(
        context.repository,
        evaluator.evaluate(
            artifact=context.artifact,
            policy=policy,
            runs=runs,
            findings=findings,
            auto_approve_enabled=original_gate,
        ),
        policy,
        artifact_id=str(context.artifact["id"]),
        policy_id=policy_id,
    )
    interrupted_run = next(
        (
            run
            for run in reversed(runs)
            if run.get("type") == ROUTING_STAGE_NAME
            and run.get("status") == "running"
            and str(run.get("policy_version_id") or "") == policy_id
            and str(run.get("input_sha256") or "") == evaluation.coverage_sha256
            and str(run.get("idempotency_key") or "").startswith(job_run_prefix)
        ),
        None,
    )
    if interrupted_run is None:
        return None
    if evaluation.target_status != status or not await _route_side_effect_matches(
        context, evaluation
    ):
        conflict_coverage = {
            "outcome": "failed",
            "complete": False,
            "stage_name": ROUTING_STAGE_NAME,
            "route": evaluation.kind.value,
            "target_status": evaluation.target_status,
            "observed_status": status,
            "error_code": "artifact_route_conflict",
        }
        await context.repository.complete_review_run(
            str(interrupted_run["id"]),
            {
                "status": "failed",
                "summary": "自动路由被并发人工决定终止",
                "coverage": conflict_coverage,
                "error_code": "artifact_route_conflict",
                "input_sha256": evaluation.coverage_sha256,
            },
        )
        return StageOutcome.terminal_failure(
            "artifact_route_conflict",
            "Artifact was decided by another reviewer while routing was in progress",
            details={"coverage": conflict_coverage},
        )

    coverage = _completed_coverage(evaluation)
    await context.repository.complete_review_run(
        str(interrupted_run["id"]),
        {
            "status": "succeeded",
            "summary": evaluation.summary,
            "coverage": coverage,
            "input_sha256": evaluation.coverage_sha256,
            "output_sha256": evaluation.coverage_sha256,
            "raw_result": {"normalized_evaluation": dict(evaluation.coverage)},
        },
    )
    await context.repository.update_artifact_review_coverage(
        str(context.artifact["id"]),
        {
            "policy_version_id": policy_id,
            "routing": dict(evaluation.coverage),
        },
        automated_review_completed=True,
    )
    await _emit_route_status(context, context.artifact, evaluation)
    return StageOutcome.completed(
        "Automated routing recovered an interrupted completion",
        coverage={**coverage, "recovered": True},
    )


async def _route_side_effect_matches(
    context: StageContext,
    evaluation: RoutingEvaluation,
) -> bool:
    if evaluation.kind is RouteKind.MANUAL_REVIEW:
        return True
    expected_action = {
        RouteKind.AUTO_APPROVE: "auto_approve",
        RouteKind.AUTO_REJECT: "auto_reject",
    }[evaluation.kind]
    decisions = await context.repository.list_review_decisions(str(context.artifact["id"]))
    return any(
        decision.get("action") == expected_action
        and decision.get("source") == "policy"
        and str(decision.get("policy_version_id") or "")
        == str(context.artifact.get("policy_version_id") or "")
        and str(decision.get("coverage_sha256") or "") == evaluation.coverage_sha256
        and str(decision.get("to_status") or "") == evaluation.target_status
        for decision in decisions
    )


def _completed_coverage(evaluation: RoutingEvaluation) -> dict[str, Any]:
    return {
        **dict(evaluation.coverage),
        "outcome": "completed",
        "stage_name": ROUTING_STAGE_NAME,
        "route": evaluation.kind.value,
        "target_status": evaluation.target_status,
        "auto_approved": evaluation.kind is RouteKind.AUTO_APPROVE,
        "auto_rejected": evaluation.kind is RouteKind.AUTO_REJECT,
        "manual_review_required": evaluation.kind is RouteKind.MANUAL_REVIEW,
    }


def _terminal_run_outcome(run: Mapping[str, Any]) -> StageOutcome | None:
    coverage = dict(run.get("coverage") or {})
    if run.get("status") == "succeeded":
        return StageOutcome.completed(
            "Automated routing run was already completed",
            coverage={**coverage, "recovered": True},
        )
    if run.get("status") in {"failed", "timed_out", "cancelled"}:
        return StageOutcome.terminal_failure(
            str(run.get("error_code") or "artifact_route_conflict"),
            "Automated routing run previously failed",
            details={"coverage": {**coverage, "recovered": True}},
        )
    return None


async def _emit_route_status(
    context: StageContext,
    artifact: Mapping[str, Any],
    evaluation: RoutingEvaluation,
) -> None:
    event_type, suffix = {
        RouteKind.AUTO_REJECT: ("artifact_rejected", "auto-rejected"),
        RouteKind.MANUAL_REVIEW: ("artifact_pending_review", "pending-review"),
        RouteKind.AUTO_APPROVE: ("artifact_approved", "auto-approved"),
    }[evaluation.kind]
    await context.with_snapshots(artifact=artifact).emit_status(
        event_type,
        suffix,
        {
            "review_mode": (artifact.get("review_coverage") or {}).get("review_mode"),
            "reason_codes": list(evaluation.reason_codes),
            "risk_level": evaluation.risk_level,
            "critical": evaluation.risk_level == "critical",
        },
    )
