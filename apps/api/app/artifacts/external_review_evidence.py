"""Evidence materialization and status projection for the External Review Protocol v1.2."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from packaging.utils import canonicalize_name

from .external_review_contract import (
    ADVISORY_OPTIONAL_CHECKS,
    AdvisoryCheckResult,
    ArchiveVerifyCheck,
    CheckId,
    DecisionModelCheck,
    CheckStatus,
    EgressObservationCheck,
    OcrDeepReviewCheck,
    OsvDependencyCheck,
    PyrightTypecheckCheck,
    ReportFinding,
    ReportStatus,
    RETRYABLE_REVIEWER_CODES,
    ReviewReport,
    ReviewRequest,
    RuntimeCheck,
    SOURCE_ANOMALY_CODES,
    Severity,
    StaticAstGraphCheck,
    TERMINAL_REPORT_STATUSES,
    TriageSmallLlmCheck,
    YaraOfflineCheck,
)
from .metadata_runtime import MINIMUM_STAGE, SHADOW_STAGE, SHADOW_TOOL
from .models import ReviewRunType, is_framework_baseline_dependency_finding, risk_rank
from .policy import ReviewPolicyV1, is_declaration_free_policy, policy_is_external_compatible
from .redaction import redact_llm_text

_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_IMAGE_DIGEST_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
_REASON_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,95}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+/-]{0,159}$")

TRANSIENT_RETRYABLE_ERROR_CODES = RETRYABLE_REVIEWER_CODES | frozenset(
    {
        "reviewer_unavailable",
        "upstream_timeout",
        "reviewer_timeout",
        "service_unavailable",
    }
)

_OCR_DEGRADED_ERROR_CODES = frozenset(
    {
        "ocr_partial",
        "ocr_budget_exhausted",
        "ocr_timeout",
        "llm_unavailable",
    }
)

_CHECK_TO_FINDING_SOURCE: dict[CheckId, str] = {
    CheckId.ARCHIVE_VERIFY: "precheck",
    CheckId.STATIC_AST_GRAPH: "static",
    CheckId.YARA_OFFLINE: "yara",
    CheckId.RUNTIME: "runtime",
    CheckId.OSV_DEPENDENCY: "dependency",
    CheckId.EGRESS_OBSERVATION: "runtime",
    CheckId.DECISION_MODEL: "llm",
    CheckId.TRIAGE_SMALL_LLM: "llm",
    CheckId.OCR_DEEP_REVIEW: "llm",
    CheckId.PYRIGHT_TYPECHECK: "static",
}

_MODEL_CHECK_IDS = frozenset(
    {CheckId.DECISION_MODEL, CheckId.TRIAGE_SMALL_LLM, CheckId.OCR_DEEP_REVIEW}
)

_TOOL_TO_COMPONENT: dict[str, str] = {
    "reviewer": "reviewer",
    "archive_verify": "archive_verify",
    "static": "static_ast_graph",
    "import_graph": "static_ast_graph",
    "static_ast_graph": "static_ast_graph",
    "yara": "yara_offline",
    "yara_offline": "yara_offline",
    "runtime": "runtime",
    "dependency": "osv_dependency",
    "osv": "osv_dependency",
    "osv_dependency": "osv_dependency",
    "egress": "egress_observation",
    "egress_observation": "egress_observation",
    "triage": "triage_small_llm",
    "decision_model": "decision_model",
    "triage_small_llm": "triage_small_llm",
    "ocr": "ocr_deep_review",
    "ocr_deep_review": "ocr_deep_review",
    "pyright": "pyright_typecheck",
    "pyright_typecheck": "pyright_typecheck",
}


def _as_mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _optional_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


@dataclass(slots=True)
class MaterializedReviewEvidence:
    runs: list[dict[str, Any]]
    findings: list[dict[str, Any]]
    suggested_category: str = ""
    category_confidence: float | None = None
    category_reason: str = ""
    dispatched_category: str = ""
    retryable_failure: bool = False
    retry_reason: str = ""
    has_deterministic_blocker: bool = False
    verification_issues: list[str] = field(default_factory=list)
    source_verification_scope: str = ""


def materialize_review_report(
    *,
    report: ReviewReport,
    request_row: Mapping[str, Any],
    artifact: Mapping[str, Any],
    policy: ReviewPolicyV1,
    artifact_files: Sequence[Mapping[str, Any]],
    precheck_selection_data: Mapping[str, Any],
) -> MaterializedReviewEvidence:
    """Verify an external terminal ReviewReport and materialize review runs and findings."""
    if report.status not in TERMINAL_REPORT_STATUSES or report.checks is None:
        raise ValueError("external_review_report_not_terminal")

    _verify_report_identity(report=report, request_row=request_row, artifact=artifact)
    source_snapshot = _as_mapping(request_row.get("source_snapshot"))
    raw_source_size = source_snapshot.get("size_bytes")
    source_size = (
        raw_source_size
        if isinstance(raw_source_size, int) and not isinstance(raw_source_size, bool)
        else None
    )
    dispatched_category = ""
    if request_row.get("request_body"):
        dispatched_request = ReviewRequest.model_validate_json(request_row["request_body"])
        dispatched_category = str(dispatched_request.metadata.category or "").strip()

    verification_issues: list[str] = []
    runs: list[dict[str, Any]] = []
    run_lookup: dict[tuple[CheckId, str], dict[str, Any]] = {}
    runtime_checks_by_target: dict[str, RuntimeCheck] = {}
    egress_events_by_id: dict[str, dict[str, Any]] = {}

    for check in report.checks:
        if isinstance(check, RuntimeCheck):
            runtime_checks_by_target[check.target.name] = check
        elif isinstance(check, EgressObservationCheck):
            for event in check.evidence.events:
                egress_events_by_id[event.event_id] = event.model_dump(mode="json")

    for check in report.checks:
        if isinstance(check, StaticAstGraphCheck):
            static_run, graph_run = _materialize_static_ast_graph(
                check=check,
                report=report,
                verification_issues=verification_issues,
            )
            runs.extend((static_run, graph_run))
            run_lookup[(CheckId.STATIC_AST_GRAPH, "")] = static_run
            continue

        if isinstance(check, RuntimeCheck):
            run = _materialize_runtime_check(
                check=check,
                report=report,
                policy=policy,
                precheck_selection_data=precheck_selection_data,
                verification_issues=verification_issues,
            )
            runs.append(run)
            run_lookup[(CheckId.RUNTIME, check.target.name)] = run
            continue

        if isinstance(check, OsvDependencyCheck):
            paired_runtime = runtime_checks_by_target.get(check.target.name)
            run = _materialize_dependency_check(
                check=check,
                report=report,
                policy=policy,
                paired_runtime=paired_runtime,
                verification_issues=verification_issues,
            )
            runs.append(run)
            run_lookup[(CheckId.OSV_DEPENDENCY, check.target.name)] = run
            continue

        if isinstance(check, DecisionModelCheck):
            run = _materialize_decision_check(check=check, report=report)
            runs.append(run)
            run_lookup[(CheckId.DECISION_MODEL, "")] = run
            continue

        if isinstance(check, OcrDeepReviewCheck):
            run = _materialize_ocr_check(
                check=check,
                report=report,
                verification_issues=verification_issues,
            )
            runs.append(run)
            run_lookup[(CheckId.OCR_DEEP_REVIEW, "")] = run
            continue

        if isinstance(check, TriageSmallLlmCheck):
            run = _materialize_triage_check(
                check=check,
                report=report,
            )
            runs.append(run)
            run_lookup[(CheckId.TRIAGE_SMALL_LLM, "")] = run
            continue

        if isinstance(check, ArchiveVerifyCheck):
            run = _materialize_archive_verify_check(
                check=check,
                report=report,
                expected_archive_sha=report.archive_sha256,
                expected_tree_sha=str(artifact.get("tree_sha256") or ""),
                expected_size=source_size,
                verification_issues=verification_issues,
            )
            runs.append(run)
            run_lookup[(CheckId.ARCHIVE_VERIFY, "")] = run
            continue

        if isinstance(check, YaraOfflineCheck):
            run = _materialize_yara_check(
                check=check,
                report=report,
                verification_issues=verification_issues,
            )
            runs.append(run)
            run_lookup[(CheckId.YARA_OFFLINE, "")] = run
            continue

        if isinstance(check, EgressObservationCheck):
            run = _materialize_egress_check(
                check=check,
                report=report,
            )
            runs.append(run)
            run_lookup[(CheckId.EGRESS_OBSERVATION, "")] = run
            continue

        if isinstance(check, PyrightTypecheckCheck):
            run = _materialize_pyright_check(check=check, report=report)
            runs.append(run)
            run_lookup[(CheckId.PYRIGHT_TYPECHECK, "")] = run
            continue

    for check in report.advisory_checks or ():
        runs.append(_materialize_advisory_check(check=check, report=report))
    decision_check = next(
        (check for check in report.checks if isinstance(check, DecisionModelCheck)), None
    )
    if (
        report.status in TERMINAL_REPORT_STATUSES
        and decision_check is not None
        and decision_check.status is CheckStatus.COMPLETED
        and decision_check.evidence.needs_ocr is True
    ):
        ocr_run = run_lookup.get((CheckId.OCR_DEEP_REVIEW, ""))
        if ocr_run is None:
            raise ValueError("decision_model_requires_ocr")

    files_by_path = {str(item["path"]): item for item in artifact_files if item.get("path")}
    findings: list[dict[str, Any]] = []
    findings_by_fp: dict[str, dict[str, Any]] = {}
    for item in report.findings or ():
        target_name = item.target.name if item.target is not None else ""
        target_run = run_lookup.get((item.check_id, target_name)) or run_lookup.get(
            (item.check_id, "")
        )
        if target_run is None:
            verification_issues.append(
                f"finding_check_missing:{item.check_id.value}:{item.rule_id}"
            )
            continue
        materialized_finding = _materialize_finding(
            finding=item,
            artifact_id=report.artifact_id,
            run=target_run,
            files_by_path=files_by_path,
            egress_events_by_id=egress_events_by_id,
            verification_issues=verification_issues,
        )
        fp = str(materialized_finding["fingerprint"])
        previous_fp = findings_by_fp.get(fp)
        if previous_fp is None:
            findings_by_fp[fp] = materialized_finding
            findings.append(materialized_finding)
        elif _should_replace_finding(previous_fp, materialized_finding):
            findings_by_fp[fp] = materialized_finding
            for index, entry in enumerate(findings):
                if entry is previous_fp:
                    findings[index] = materialized_finding
                    break
    _verify_osv_attribution_counts(
        report=report,
        run_lookup=run_lookup,
        findings=findings,
        verification_issues=verification_issues,
    )

    allowed_categories = {cat.value for cat in policy.category.allowed_categories}
    raw_category = str(report.suggested_category or "").strip()
    suggested_category = raw_category if raw_category in allowed_categories else ""
    category_confidence = report.category_confidence if suggested_category else None
    category_reason = (
        redact_llm_text(str(report.category_reason or ""), maximum=500)
        if suggested_category
        else ""
    )

    reject_rank = risk_rank(policy.routing.deterministic_reject_at.value)
    shadow_run_ids = {str(run["id"]) for run in runs if _is_shadow_run_dict(run)}
    has_deterministic_finding_blocker = any(
        bool(finding.get("deterministic"))
        and not is_framework_baseline_dependency_finding(finding)
        and str(finding.get("run_id") or "") not in shadow_run_ids
        and risk_rank(str(finding.get("severity") or "info")) >= reject_rank
        for finding in findings
    )
    has_deterministic_check_blocker = any(
        str(run.get("type") or "")
        in {
            "archive_verify",
            "static",
            "import_graph",
            "yara",
            "runtime",
            "dependency",
            "egress_observation",
        }
        and str(run.get("id") or "") not in shadow_run_ids
        and (run.get("coverage") or {}).get("outcome") == "blocked"
        for run in runs
    )
    has_deterministic_blocker = has_deterministic_finding_blocker or has_deterministic_check_blocker

    is_source_anomaly = report.error_code in SOURCE_ANOMALY_CODES or any(
        check.reason in SOURCE_ANOMALY_CODES for check in report.checks
    )
    retryable_failure = (
        report.status is ReportStatus.FAILED
        and not has_deterministic_blocker
        and not is_source_anomaly
        and report.error_code in TRANSIENT_RETRYABLE_ERROR_CODES
    )
    retry_reason = report.error_code if retryable_failure else ""

    return MaterializedReviewEvidence(
        runs=runs,
        findings=findings,
        suggested_category=suggested_category,
        category_confidence=category_confidence,
        category_reason=category_reason,
        dispatched_category=dispatched_category,
        retryable_failure=retryable_failure,
        retry_reason=retry_reason,
        has_deterministic_blocker=has_deterministic_blocker,
        verification_issues=verification_issues,
        source_verification_scope=(
            report.source_verification.scope if report.source_verification is not None else ""
        ),
    )


def heartbeat_to_worker_payload(
    heartbeat: Any,
    *,
    ttl_seconds: int,
) -> dict[str, Any]:
    """Convert a ReviewerHeartbeat contract model into normalize_worker_heartbeat arguments."""
    sampled_at = _format_utc(heartbeat.sampled_at)
    ruleset_updated_at = (
        _format_utc(heartbeat.ruleset_updated_at)
        if heartbeat.ruleset_updated_at is not None
        else ""
    )
    raw_component_timestamps = getattr(heartbeat, "component_data_updated_at", None) or {}
    has_component_timestamps = bool(raw_component_timestamps)
    component_timestamps: dict[str, str] = {}
    for raw_tool_name, raw_updated_at in raw_component_timestamps.items():
        tool_name = str(raw_tool_name).strip()
        component_name = _TOOL_TO_COMPONENT.get(tool_name)
        if not component_name or component_name == "reviewer" or raw_updated_at is None:
            continue
        if component_name not in component_timestamps or tool_name == component_name:
            component_timestamps[component_name] = _format_utc(raw_updated_at)

    reviewer_version = _sanitize_version(heartbeat.tool_versions.get("reviewer") or "")
    reviewer_reason = _sanitize_reason(heartbeat.reason) if not heartbeat.ready else ""
    components: dict[str, dict[str, Any]] = {
        "reviewer": {
            "ready": bool(heartbeat.ready),
            "reason": reviewer_reason,
            "version": reviewer_version,
            "data_updated_at": ruleset_updated_at,
        }
    }
    for tool_name, raw_version in heartbeat.tool_versions.items():
        component_name = _TOOL_TO_COMPONENT.get(str(tool_name).strip())
        if not component_name or component_name == "reviewer":
            continue
        version_str = _sanitize_version(raw_version)
        existing = components.get(component_name)
        if existing is not None and existing.get("version"):
            continue
        component_entry: dict[str, Any] = {
            "ready": bool(heartbeat.ready),
            "reason": "" if heartbeat.ready else (reviewer_reason or f"{component_name}_not_ready"),
            "version": version_str,
            "data_updated_at": (
                ruleset_updated_at if component_name in {"yara_offline", "osv_dependency"} else ""
            ),
        }
        if has_component_timestamps:
            component_entry["data_updated_at_independent"] = True
        components[component_name] = component_entry

    for component_name, component_entry in components.items():
        if component_name == "reviewer":
            continue
        if component_name in component_timestamps:
            component_entry["data_updated_at"] = component_timestamps[component_name]
        elif has_component_timestamps and component_name in {
            "yara_offline",
            "osv_dependency",
        }:
            component_entry["data_updated_at"] = ""

    return {
        "worker_kind": "external_reviewer",
        "worker_id": str(heartbeat.reviewer_id),
        "instance_id": str(heartbeat.instance_id),
        "heartbeat_id": str(heartbeat.heartbeat_id),
        "sampled_at": sampled_at,
        "ttl_seconds": int(ttl_seconds),
        "capacity": int(heartbeat.capacity),
        "active_count": int(heartbeat.active_count),
        "queue_length": int(heartbeat.queue_length),
        "tool_versions": dict(heartbeat.tool_versions),
        "ruleset_updated_at": ruleset_updated_at or None,
        "components": components,
    }


def project_external_review_status(
    requests: Sequence[Mapping[str, Any]],
    *,
    policy: ReviewPolicyV1 | None = None,
    latest_report_payload: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Project external_review_requests rows into PublicExternalReviewStatus."""
    policy_compatible, incompatible_stages = (
        policy_is_external_compatible(policy) if policy is not None else (True, [])
    )
    if not requests:
        return None

    selected = max(
        requests,
        key=lambda item: (
            int(item.get("attempt") or 0),
            1 if str(item.get("request_state") or "") == "active" else 0,
            str(item.get("created_at") or ""),
        ),
    )
    phase = str(selected.get("phase") or "pending_dispatch")
    target_snapshot = _as_mapping(selected.get("target_snapshot"))
    queue_position: int | None = None
    if phase == "queued":
        raw_pos = target_snapshot.get("queue_position")
        if raw_pos is None and isinstance(latest_report_payload, Mapping):
            progress = latest_report_payload.get("progress")
            if isinstance(progress, Mapping):
                raw_pos = _as_mapping(progress).get("queue_position")
        if isinstance(raw_pos, int) and not isinstance(raw_pos, bool) and raw_pos >= 1:
            queue_position = raw_pos

    degradation_reasons: list[str] = []

    def _add_reason(value: Any) -> None:
        code = str(value or "").strip()
        if code and code not in degradation_reasons:
            degradation_reasons.append(code)

    snapshot_reasons = target_snapshot.get("degradation_reasons")
    if isinstance(snapshot_reasons, Sequence) and not isinstance(snapshot_reasons, (str, bytes)):
        for item in snapshot_reasons:
            _add_reason(item)

    if isinstance(latest_report_payload, Mapping):
        if latest_report_payload.get("status") in {"degraded", "failed"}:
            _add_reason(latest_report_payload.get("error_code"))
        advisory_optional_ids = {item.value for item in ADVISORY_OPTIONAL_CHECKS}
        for raw_check in latest_report_payload.get("checks") or ():
            check = _as_mapping(raw_check)
            if (
                isinstance(raw_check, Mapping)
                and check.get("id") not in advisory_optional_ids
                and check.get("status")
                in {
                    "degraded",
                    "failed",
                    "blocked",
                }
            ):
                _add_reason(check.get("reason"))

    terminal_status = str(selected.get("terminal_status") or "")
    terminal_reason = str(selected.get("terminal_reason") or "")
    if terminal_status in {
        "degraded",
        "failed",
        "queue_timeout",
        "execution_timeout",
        "external_review_timeout",
    }:
        _add_reason(terminal_reason)

    return {
        "request_id": str(selected["request_id"]),
        "attempt": int(selected.get("attempt") or 1),
        "reviewer_id": str(selected.get("reviewer_id") or ""),
        "policy_version_id": str(selected.get("policy_version_id") or ""),
        "phase": phase,
        "request_state": str(selected.get("request_state") or "active"),
        "queue_position": queue_position,
        "queued_at": selected.get("queued_at"),
        "started_at": selected.get("started_at"),
        "last_heartbeat_at": selected.get("last_heartbeat_at"),
        "queue_deadline_at": selected.get("queue_deadline_at"),
        "execution_deadline_at": selected.get("execution_deadline_at"),
        "deadline_at": selected.get("deadline_at"),
        "finished_at": selected.get("finished_at"),
        "terminal_status": terminal_status,
        "terminal_reason": terminal_reason,
        "degradation_reasons": degradation_reasons,
        "policy_compatible": policy_compatible,
        "incompatible_stages": list(incompatible_stages),
    }


def _verify_report_identity(
    *,
    report: ReviewReport,
    request_row: Mapping[str, Any],
    artifact: Mapping[str, Any],
) -> None:
    source_snapshot = _as_mapping(request_row.get("source_snapshot"))
    req_id = str(request_row.get("request_id") or "")
    req_attempt = int(request_row.get("attempt") or 0)
    req_artifact_id = str(request_row.get("artifact_id") or "")
    art_id = str(artifact.get("id") or "")
    req_policy_id = str(request_row.get("policy_version_id") or "")
    art_policy_id = str(artifact.get("policy_version_id") or "")

    snap_archive_sha = str(source_snapshot.get("archive_sha256") or "").lower()
    art_archive_sha = str(artifact.get("archive_sha256") or "").lower()
    expected_archive_sha = snap_archive_sha or art_archive_sha

    snap_tree_sha = str(source_snapshot.get("tree_sha256") or "").lower()
    art_tree_sha = str(artifact.get("tree_sha256") or "").lower()
    expected_tree_sha = snap_tree_sha or art_tree_sha

    if (
        not req_id
        or report.request_id != req_id
        or report.attempt != req_attempt
        or report.artifact_id != req_artifact_id
        or (art_id and report.artifact_id != art_id)
        or report.policy_version_id != req_policy_id
        or (art_policy_id and report.policy_version_id != art_policy_id)
        or not expected_archive_sha
        or (snap_archive_sha and art_archive_sha and snap_archive_sha != art_archive_sha)
        or (snap_tree_sha and art_tree_sha and snap_tree_sha != art_tree_sha)
        or report.archive_sha256 != expected_archive_sha
    ):
        raise ValueError("external_review_conflict")

    expected_size = source_snapshot.get("size_bytes")
    if artifact.get("size_bytes") is not None and artifact["size_bytes"] != expected_size:
        raise ValueError("external_review_conflict")
    target_snapshot = _as_mapping(request_row.get("target_snapshot"))
    base = source_snapshot.get("base")
    requires_full = _optional_bool(target_snapshot.get("full_review_required"))
    if "request_body" in request_row:
        _verify_dispatch_snapshot(request_row, source_snapshot, requires_full)

    measured = report.source_verification
    if measured is None:
        raise ValueError("external_review_conflict")
    # Source failures report the bytes actually received, not the expected digest or size.
    source_failure = (
        report.status is ReportStatus.FAILED and report.error_code in SOURCE_ANOMALY_CODES
    )
    if not source_failure:
        completed = report.status is ReportStatus.COMPLETED
        if completed or measured.archive_sha256 is not None:
            if measured.archive_sha256 != expected_archive_sha:
                raise ValueError("external_review_conflict")
        if expected_tree_sha and (completed or measured.tree_sha256 is not None):
            if measured.tree_sha256 != expected_tree_sha:
                raise ValueError("external_review_conflict")
        if measured.archive_size_bytes is not None and (
            expected_size is None or measured.archive_size_bytes != expected_size
        ):
            raise ValueError("external_review_conflict")
    if measured.scope == "unverified":
        if report.status is ReportStatus.COMPLETED:
            raise ValueError("external_review_conflict")
        return
    if measured.scope == "incremental" and requires_full is not False:
        raise ValueError("external_review_conflict")

    # A full scan can discard an unavailable base even if the request supplied one.
    if (
        measured.scope == "full"
        and measured.base_archive_sha256 is None
        and measured.base_tree_sha256 is None
    ):
        return
    if not isinstance(base, Mapping):
        raise ValueError("external_review_conflict")
    base = _as_mapping(base)
    if (
        not measured.base_archive_sha256
        or not measured.base_tree_sha256
        or measured.base_archive_sha256 == expected_archive_sha
        or measured.base_archive_sha256 != base.get("archive_sha256")
        or measured.base_tree_sha256 != base.get("tree_sha256")
    ):
        raise ValueError("external_review_conflict")


def _verify_dispatch_snapshot(
    row: Mapping[str, Any], source: Mapping[str, object], requires_full: bool | None
) -> None:
    """Check the stored scope and archive bindings against the original dispatch bytes."""
    try:
        request = ReviewRequest.model_validate_json(row["request_body"])
    except ValueError as exc:
        raise ValueError("external_review_conflict") from exc
    if (
        request.request_id != row["request_id"]
        or request.attempt != row["attempt"]
        or request.artifact_id != row["artifact_id"]
        or request.policy_version_id != row["policy_version_id"]
        or request.technical_context.full_review_required is not requires_full
        or request.source.archive_sha256 != source.get("archive_sha256")
        or request.source.tree_sha256 != source.get("tree_sha256")
        or request.source.archive_size_bytes != source.get("size_bytes")
    ):
        raise ValueError("external_review_conflict")

    base = source.get("base")
    bound = request.base_source
    if base is None:
        if bound is None:
            return
        raise ValueError("external_review_conflict")
    if not isinstance(base, Mapping) or bound is None:
        raise ValueError("external_review_conflict")
    base = _as_mapping(base)
    if (
        bound.artifact_id != base.get("artifact_id")
        or bound.archive_sha256 != base.get("archive_sha256")
        or bound.tree_sha256 != base.get("tree_sha256")
        or bound.archive_size_bytes != base.get("size_bytes")
    ):
        raise ValueError("external_review_conflict")


def _materialize_archive_verify_check(
    *,
    check: ArchiveVerifyCheck,
    report: ReviewReport,
    expected_archive_sha: str,
    expected_tree_sha: str = "",
    expected_size: int | None = None,
    verification_issues: list[str],
) -> dict[str, Any]:
    ev = check.evidence
    status, outcome, complete, error_code = _map_check_status(check.status, check.reason)
    if check.status is CheckStatus.COMPLETED:
        measured = report.source_verification
        if (
            ev.archive_sha256 != expected_archive_sha
            or (expected_tree_sha and ev.tree_sha256 != expected_tree_sha)
            or measured is None
            or ev.scope != measured.scope
            or ev.archive_sha256 != measured.archive_sha256
            or ev.tree_sha256 != measured.tree_sha256
            or ev.base_archive_sha256 != measured.base_archive_sha256
            or ev.base_tree_sha256 != measured.base_tree_sha256
        ):
            raise ValueError("external_review_conflict")
        for size in (ev.archive_size_bytes, measured.archive_size_bytes):
            if size is not None and expected_size is not None and size != expected_size:
                raise ValueError("external_review_conflict")
        if (
            ev.archive_size_bytes is not None
            and measured.archive_size_bytes is not None
            and ev.archive_size_bytes != measured.archive_size_bytes
        ):
            raise ValueError("external_review_conflict")
    elif ev.archive_sha256 is not None and ev.archive_sha256 != expected_archive_sha:
        if not (report.status is ReportStatus.FAILED and report.error_code in SOURCE_ANOMALY_CODES):
            verification_issues.append("archive_verify_digest_mismatch")

    coverage = {
        "outcome": outcome,
        "complete": complete,
        "stage_name": "archive_verify",
        "scope": ev.scope,
        "archive_sha256": ev.archive_sha256,
        "tree_sha256": ev.tree_sha256,
        "archive_size_bytes": ev.archive_size_bytes,
        "changed_path_count": ev.changed_path_count,
        "changed_paths": list(ev.changed_paths),
        "error_code": error_code,
    }
    return _base_run_dict(
        report=report,
        run_type="archive_verify",
        stage_key="archive_verify",
        status=status,
        summary=_check_summary("archive_verify", outcome, error_code),
        error_code=error_code,
        tool_name="archive_verify",
        tool_version=check.version,
        input_sha256=expected_archive_sha,
        output_sha256=_canonical_sha256(ev.model_dump(mode="json")),
        coverage=coverage,
        raw_result=ev.model_dump(mode="json"),
    )


def _materialize_static_ast_graph(
    *,
    check: StaticAstGraphCheck,
    report: ReviewReport,
    verification_issues: list[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    ev = getattr(check, "evidence", None)
    static_ev = getattr(ev, "static", None)
    ig_ev = getattr(ev, "import_graph", None)

    base_status, base_outcome, base_complete, base_error = _map_check_status(
        check.status, check.reason
    )

    if static_ev is None:
        verification_issues.append("static_ast_graph_missing_static_evidence")
        static_status, static_outcome, static_complete = "failed", "degraded", False
        static_error = base_error or "static_evidence_missing"
        static_raw: dict[str, Any] = {}
        static_ruleset = ""
    else:
        static_status, static_outcome, static_complete, static_error = (
            base_status,
            base_outcome,
            base_complete,
            base_error,
        )
        static_raw = static_ev.model_dump(mode="json")
        static_ruleset = static_ev.ruleset_version

    diagnostic_reasons: list[str] = []
    static_meta = _meta_dict(ev)
    if isinstance(static_meta, Mapping):
        raw_reasons = static_meta.get("import_graph_reasons")
        if isinstance(raw_reasons, str):
            diagnostic_reasons = [item[:256] for item in raw_reasons.splitlines() if item][:200]
        elif isinstance(raw_reasons, (list, tuple)):
            diagnostic_reasons = [str(item)[:256] for item in raw_reasons[:200]]

    static_coverage = {
        "outcome": static_outcome,
        "complete": static_complete,
        "stage_name": "static",
        "ruleset_version": static_ruleset,
        "scanned_file_count": getattr(static_ev, "scanned_file_count", 0),
        "finding_count": getattr(static_ev, "finding_count", 0),
        "entrypoints": list(getattr(static_ev, "entrypoints", ())),
        "diagnostic_reasons": diagnostic_reasons,
        "error_code": static_error,
    }
    static_run = _base_run_dict(
        report=report,
        run_type="static",
        stage_key="static",
        status=static_status,
        summary=_check_summary("static", static_outcome, static_error),
        error_code=static_error,
        ruleset_version=static_ruleset,
        tool_name="static",
        tool_version=check.version,
        input_sha256=report.archive_sha256,
        output_sha256=_canonical_sha256(static_raw),
        coverage=static_coverage,
        raw_result=static_raw,
    )

    if ig_ev is None:
        verification_issues.append("static_ast_graph_missing_import_graph_evidence")
        ig_status, ig_outcome, ig_complete = "failed", "degraded", False
        ig_error = base_error or "import_graph_evidence_missing"
        ig_raw: dict[str, Any] = {}
        ig_tool_version = check.version
    elif not ig_ev.complete:
        ig_raw = ig_ev.model_dump(mode="json")
        ig_tool_version = ig_ev.tool_version
        if base_outcome == "completed":
            verification_issues.append("import_graph_marked_incomplete")
        if base_outcome in {"skipped", "blocked", "failed"}:
            ig_status, ig_outcome, ig_complete = base_status, base_outcome, False
            ig_error = base_error or "import_graph_incomplete"
        else:
            ig_status, ig_outcome, ig_complete = "failed", "degraded", False
            ig_error = base_error or "import_graph_incomplete"
    else:
        ig_raw = ig_ev.model_dump(mode="json")
        ig_tool_version = ig_ev.tool_version
        ig_status, ig_outcome, ig_complete, ig_error = (
            base_status,
            base_outcome,
            base_complete,
            base_error,
        )

    graph_diagnostic_reasons: list[str] = []
    graph_meta = static_meta
    if isinstance(graph_meta, Mapping):
        raw_reasons = graph_meta.get("import_graph_reasons")
        if isinstance(raw_reasons, str):
            graph_diagnostic_reasons = [item[:256] for item in raw_reasons.splitlines() if item][
                :200
            ]
        elif isinstance(raw_reasons, (list, tuple)):
            graph_diagnostic_reasons = [str(item)[:256] for item in raw_reasons[:200]]

    ig_coverage = {
        "outcome": ig_outcome,
        "complete": ig_complete,
        "stage_name": "import_graph",
        "node_count": getattr(ig_ev, "node_count", 0),
        "edge_count": getattr(ig_ev, "edge_count", 0),
        "reachable_path_count": getattr(ig_ev, "reachable_path_count", 0),
        "unreachable_path_count": getattr(ig_ev, "unreachable_path_count", 0),
        "entrypoints": list(getattr(ig_ev, "entrypoints", ())),
        "diagnostic_reasons": graph_diagnostic_reasons,
        "error_code": ig_error,
    }
    ig_run = _base_run_dict(
        report=report,
        run_type="import_graph",
        stage_key="import_graph",
        status=ig_status,
        summary=_check_summary("import_graph", ig_outcome, ig_error),
        error_code=ig_error,
        tool_name="import_graph",
        tool_version=ig_tool_version,
        input_sha256=report.archive_sha256,
        output_sha256=_canonical_sha256(ig_raw),
        coverage=ig_coverage,
        raw_result=ig_raw,
    )
    return static_run, ig_run


def _materialize_yara_check(
    *,
    check: YaraOfflineCheck,
    report: ReviewReport,
    verification_issues: list[str],
) -> dict[str, Any]:
    ev = check.evidence
    status, outcome, complete, error_code = _map_check_status(check.status, check.reason)
    if check.status is CheckStatus.COMPLETED and not (
        ev.ruleset_version and ev.ruleset_sha256 and ev.ruleset_activated_at
    ):
        verification_issues.append("yara_evidence_incomplete")
        status, outcome, complete = "failed", "degraded", False
        error_code = error_code or "yara_ruleset_incomplete"

    activated_at = (
        _format_utc(ev.ruleset_activated_at) if ev.ruleset_activated_at is not None else ""
    )
    coverage = {
        "outcome": outcome,
        "complete": complete,
        "stage_name": "yara",
        "ruleset_version": ev.ruleset_version,
        "ruleset_sha256": ev.ruleset_sha256,
        "ruleset_activated_at": activated_at,
        "scanned_file_count": ev.scanned_file_count,
        "match_count": ev.match_count,
        "error_code": error_code,
    }
    return _base_run_dict(
        report=report,
        run_type="yara",
        stage_key="yara",
        status=status,
        summary=_check_summary("yara", outcome, error_code),
        error_code=error_code,
        ruleset_version=ev.ruleset_version,
        tool_name="yara",
        tool_version=check.version,
        input_sha256=report.archive_sha256,
        output_sha256=_canonical_sha256(ev.model_dump(mode="json")),
        coverage=coverage,
        raw_result=ev.model_dump(mode="json"),
    )


def _materialize_runtime_check(
    *,
    check: RuntimeCheck,
    report: ReviewReport,
    policy: ReviewPolicyV1,
    precheck_selection_data: Mapping[str, Any],
    verification_issues: list[str],
) -> dict[str, Any]:
    ev = check.evidence
    target = check.target
    is_shadow = target.role == "shadow" or target.name == SHADOW_STAGE
    is_minimum = target.role == "minimum" or target.name == MINIMUM_STAGE
    stage_name = SHADOW_STAGE if is_shadow else (MINIMUM_STAGE if is_minimum else target.name)
    tool_name = SHADOW_TOOL if is_shadow else "runtime-runner"

    verify_errors = _verify_runtime_evidence(
        check=check,
        policy=policy,
        precheck_selection_data=precheck_selection_data,
    )
    result_valid = check.status is CheckStatus.COMPLETED and not verify_errors
    status, outcome, complete, error_code = _map_check_status(check.status, check.reason)

    if check.status is CheckStatus.COMPLETED and not result_valid:
        verification_issues.extend(f"runtime:{target.name}:{err}" for err in verify_errors)
        status = "failed"
        outcome = "degraded" if (is_minimum or is_shadow) else "failed"
        complete = False
        error_code = verify_errors[0]

    image_digest = ev.container_image_digest or target.image_digest
    sbom_sha256 = ev.sbom_sha256 or ""
    meta_dict = _meta_dict(ev)
    platform = str(meta_dict.get("platform") or "linux/amd64")

    coverage: dict[str, Any] = {
        "outcome": outcome,
        "complete": complete,
        "stage_name": stage_name,
        "target_stage_name": stage_name,
        "target_role": target.role,
        "install": ev.install,
        "smoke": ev.smoke,
        "network": ev.network,
        "violation_count": ev.violation_count,
        "sbom_sha256": sbom_sha256 or None,
        "result_valid": result_valid,
        "error_code": error_code,
    }
    if is_minimum and precheck_selection_data:
        coverage["runtime_selection"] = dict(precheck_selection_data)

    raw_result = {
        "result_valid": result_valid,
        "target_role": target.role,
        "sbom_sha256": sbom_sha256 or None,
        "target": target.model_dump(mode="json"),
        "evidence": ev.model_dump(mode="json"),
        "verification_errors": verify_errors,
    }
    return _base_run_dict(
        report=report,
        run_type="runtime",
        stage_key=f"runtime:{target.name}",
        status=status,
        summary=_check_summary(stage_name, outcome, error_code),
        error_code=error_code,
        tool_name=tool_name,
        tool_version=check.version,
        input_sha256=report.archive_sha256,
        output_sha256=_canonical_sha256(raw_result),
        coverage=coverage,
        raw_result=raw_result,
        astrbot_version=target.astrbot,
        python_version=target.python,
        platform=platform,
        dependency_snapshot_sha256=sbom_sha256,
        container_image_digest=image_digest,
    )


def _verify_runtime_evidence(
    *,
    check: RuntimeCheck,
    policy: ReviewPolicyV1,
    precheck_selection_data: Mapping[str, Any],
) -> list[str]:
    ev = check.evidence
    target = check.target
    errors: list[str] = []

    if ev.install != "passed":
        errors.append("runtime_install_not_passed")
    if ev.smoke != "passed":
        errors.append("runtime_smoke_not_passed")
    if ev.network != "passed":
        errors.append("runtime_network_unverified")
    if ev.violation_count > 0:
        errors.append("runtime_violations_present")
    if ev.smoke_profile != "none":
        errors.append("runtime_smoke_profile_invalid")
    if not ev.container_image_digest or not _IMAGE_DIGEST_RE.fullmatch(ev.container_image_digest):
        errors.append("runtime_image_digest_invalid")
    if target.image_digest and ev.container_image_digest != target.image_digest:
        errors.append("runtime_image_digest_mismatch")
    if ev.astrbot_version != target.astrbot:
        errors.append("runtime_astrbot_version_mismatch")
    if ev.python_version and ev.python_version != target.python:
        errors.append("runtime_python_version_mismatch")
    if not ev.resolved_python_version:
        errors.append("runtime_resolved_python_missing")
    else:
        target_parts = target.python.split(".")
        resolved_parts = ev.resolved_python_version.split(".")
        if resolved_parts[: len(target_parts)] != target_parts:
            errors.append("runtime_resolved_python_mismatch")
    if ev.sbom_sha256 is None or not _SHA256_RE.fullmatch(ev.sbom_sha256):
        errors.append("runtime_sbom_sha256_invalid")
    declaration_free = is_declaration_free_policy(policy)
    if (
        not declaration_free
        and policy.network_profiles.install
        and ev.install_profile
        and ev.install_profile != policy.network_profiles.install
    ):
        errors.append("runtime_install_profile_mismatch")
    meta_dict = _meta_dict(ev)
    cleanup_flag = meta_dict.get("cleanup")
    if cleanup_flag in {False, "failed", "timed_out"}:
        errors.append("runtime_cleanup_failed")

    if declaration_free:
        return errors

    if target.role in {"minimum", "shadow"} or target.name in {MINIMUM_STAGE, SHADOW_STAGE}:
        if not policy.metadata_runtime:
            errors.append("runtime_selection_not_configured")
        elif precheck_selection_data.get("error"):
            errors.append("runtime_selection_error")
        else:
            sel_target = _as_mapping(precheck_selection_data.get("target"))
            expected_astrbot = str(
                precheck_selection_data.get("astrbot") or sel_target.get("astrbot_version") or ""
            )
            expected_python = str(
                precheck_selection_data.get("python") or sel_target.get("python_version") or ""
            )
            expected_digest = str(
                precheck_selection_data.get("image_digest") or sel_target.get("image_digest") or ""
            )
            if not expected_astrbot or (target.role == "minimum" and not expected_digest):
                errors.append("runtime_selection_missing")
            if expected_astrbot and target.astrbot != expected_astrbot:
                errors.append("runtime_selection_astrbot_mismatch")
            if expected_python and target.python != expected_python:
                errors.append("runtime_selection_python_mismatch")
            if expected_digest and ev.container_image_digest != expected_digest:
                errors.append("runtime_selection_image_digest_mismatch")
    else:
        allowed_pairs = {(item.astrbot, item.python) for item in policy.runtime_targets}
        if (target.astrbot, target.python) not in allowed_pairs:
            errors.append("runtime_target_not_in_policy")

    return errors


def _materialize_dependency_check(
    *,
    check: OsvDependencyCheck,
    report: ReviewReport,
    policy: ReviewPolicyV1,
    paired_runtime: RuntimeCheck | None,
    verification_issues: list[str],
) -> dict[str, Any]:
    ev = check.evidence
    target = check.target
    is_shadow = target.role == "shadow" or target.name == SHADOW_STAGE
    is_minimum = target.role == "minimum" or target.name == MINIMUM_STAGE
    target_stage_name = (
        SHADOW_STAGE if is_shadow else (MINIMUM_STAGE if is_minimum else target.name)
    )
    stage_name = f"dependency:{target_stage_name}"
    tool_name = SHADOW_TOOL if is_shadow else "osv-dependency"

    status, outcome, complete, error_code = _map_check_status(check.status, check.reason)
    sbom_sha256 = ev.sbom_sha256 or ""
    advisory_generated_at = (
        _format_utc(ev.advisory_generated_at) if ev.advisory_generated_at is not None else ""
    )

    if check.status is CheckStatus.COMPLETED:
        dep_errors: list[str] = []
        if not ev.advisory_source or not ev.advisory_sha256 or ev.advisory_generated_at is None:
            dep_errors.append("dependency_advisory_snapshot_incomplete")
        if not sbom_sha256 or not _SHA256_RE.fullmatch(sbom_sha256):
            dep_errors.append("dependency_sbom_missing")
        if paired_runtime is None:
            dep_errors.append("dependency_runtime_pair_missing")
        elif (
            paired_runtime.evidence.sbom_sha256
            and sbom_sha256
            and paired_runtime.evidence.sbom_sha256 != sbom_sha256
        ):
            dep_errors.append("dependency_sbom_mismatch")
        if ev.advisory_generated_at is not None and report.completed_at is not None:
            ref_time = report.completed_at.astimezone(UTC)
            generated = ev.advisory_generated_at.astimezone(UTC)
            if generated > ref_time + timedelta(minutes=5) or (
                ref_time - generated > timedelta(hours=policy.dependency.max_data_age_hours)
            ):
                dep_errors.append("vulnerability_data_stale")
        if dep_errors:
            verification_issues.extend(f"dependency:{target.name}:{err}" for err in dep_errors)
            status = "failed"
            outcome = "degraded"
            complete = False
            error_code = dep_errors[0]

    coverage = {
        "outcome": outcome,
        "complete": complete,
        "stage_name": stage_name,
        "target_stage_name": target_stage_name,
        "target_role": target.role,
        "sbom_sha256": sbom_sha256 or None,
        "dependency_snapshot_sha256": sbom_sha256,
        "advisory_source": ev.advisory_source,
        "advisory_generated_at": advisory_generated_at,
        "database_generated_at": advisory_generated_at,
        "advisory_sha256": ev.advisory_sha256,
        "package_count": ev.package_count,
        "vulnerability_count": ev.vulnerability_count,
        "denied_license_count": ev.denied_license_count,
        "dependency_conflict_count": ev.dependency_conflict_count,
        "direct_url_count": ev.direct_url_count,
        "vcs_count": ev.vcs_count,
        "error_code": error_code,
    }
    for field_name in (
        "framework_package_count",
        "plugin_package_count",
        "framework_vulnerability_count",
        "plugin_vulnerability_count",
    ):
        value = getattr(ev, field_name)
        if value is not None:
            coverage[field_name] = value
    raw_result = {
        **ev.model_dump(mode="json"),
        "target": target.model_dump(mode="json"),
        "target_role": target.role,
    }
    return _base_run_dict(
        report=report,
        run_type="dependency",
        stage_key=stage_name,
        status=status,
        summary=_check_summary(stage_name, outcome, error_code),
        error_code=error_code,
        ruleset_version=ev.advisory_source,
        tool_name=tool_name,
        tool_version=check.version,
        input_sha256=sbom_sha256 or report.archive_sha256,
        output_sha256=_canonical_sha256(raw_result),
        coverage=coverage,
        raw_result=raw_result,
        astrbot_version=target.astrbot,
        python_version=target.python,
        dependency_snapshot_sha256=sbom_sha256,
    )


def _materialize_egress_check(
    *,
    check: EgressObservationCheck,
    report: ReviewReport,
) -> dict[str, Any]:
    ev = check.evidence
    status, outcome, complete, error_code = _map_check_status(check.status, check.reason)
    coverage = {
        "outcome": outcome,
        "complete": complete,
        "stage_name": "egress_observation",
        "install_profile": ev.install_profile,
        "observed_domain_count": ev.observed_domain_count,
        "violation_count": ev.violation_count,
        "event_count": ev.event_count,
        "error_code": error_code,
    }
    return _base_run_dict(
        report=report,
        run_type="egress_observation",
        stage_key="egress_observation",
        status=status,
        summary=_check_summary("egress_observation", outcome, error_code),
        error_code=error_code,
        tool_name="egress_observation",
        tool_version=check.version,
        input_sha256=report.archive_sha256,
        output_sha256=_canonical_sha256(ev.model_dump(mode="json")),
        coverage=coverage,
        raw_result=ev.model_dump(mode="json"),
    )


def _materialize_decision_check(
    *,
    check: DecisionModelCheck,
    report: ReviewReport,
) -> dict[str, Any]:
    ev = check.evidence
    status, outcome, complete, error_code = _map_check_status(check.status, check.reason)
    coverage = {
        "outcome": outcome,
        "complete": complete,
        "stage_name": "decision_model",
        "model": ev.model,
        "needs_ocr": ev.needs_ocr,
        "needs_ocr_probability": ev.needs_ocr_probability,
        "confidence": ev.confidence,
        "suggested_category": ev.suggested_category,
        "category_confidence": ev.category_confidence,
        "category_probabilities": dict(ev.category_probabilities),
        "input_tokens": ev.input_tokens,
        "truncated": ev.truncated,
        "error_code": error_code,
    }
    raw_result = ev.model_dump(mode="json")
    return _base_run_dict(
        report=report,
        run_type="decision_model",
        stage_key="decision_model",
        status=status,
        summary=_check_summary("decision_model", outcome, error_code),
        error_code=error_code,
        model=ev.model,
        prompt_version="decision-v1",
        tool_name="decision_model",
        tool_version=check.version,
        input_sha256=report.archive_sha256,
        output_sha256=_canonical_sha256(raw_result),
        coverage=coverage,
        raw_result=raw_result,
    )


def _materialize_triage_check(
    *,
    check: TriageSmallLlmCheck,
    report: ReviewReport,
) -> dict[str, Any]:
    ev = check.evidence
    status, outcome, complete, error_code = _map_check_status(check.status, check.reason)
    meta_dict = _meta_dict(ev)

    triage_findings = [
        item for item in (report.findings or ()) if item.check_id is CheckId.TRIAGE_SMALL_LLM
    ]
    suspicious = bool(meta_dict.get("suspicious")) or any(
        item.severity is not Severity.INFO for item in triage_findings
    )

    confidence: float | None = None
    meta_conf = meta_dict.get("confidence")
    if (
        isinstance(meta_conf, (int, float))
        and not isinstance(meta_conf, bool)
        and math.isfinite(float(meta_conf))
    ):
        confidence = float(meta_conf)
    else:
        info_confs = [
            float(item.confidence)
            for item in triage_findings
            if item.severity is Severity.INFO
            and item.confidence is not None
            and math.isfinite(float(item.confidence))
        ]
        if info_confs:
            confidence = min(info_confs)
        else:
            all_confs = [
                float(item.confidence)
                for item in triage_findings
                if item.confidence is not None and math.isfinite(float(item.confidence))
            ]
            if all_confs:
                confidence = min(all_confs)

    coverage = {
        "outcome": outcome,
        "complete": complete,
        "stage_name": "triage_small_llm",
        "model": ev.model,
        "prompt_version": ev.prompt_version,
        "confidence": confidence,
        "suspicious": suspicious,
        "truncated": ev.truncated,
        "input_tokens": ev.input_tokens,
        "output_tokens": ev.output_tokens,
        "cost_microusd": ev.cost_microusd,
        "error_code": error_code,
    }
    raw_result = {
        **ev.model_dump(mode="json"),
        "confidence": confidence,
        "suspicious": suspicious,
    }
    return _base_run_dict(
        report=report,
        run_type="triage_small_llm",
        stage_key="triage_small_llm",
        status=status,
        summary=_check_summary("triage_small_llm", outcome, error_code),
        error_code=error_code,
        model=ev.model,
        prompt_version=ev.prompt_version,
        tool_name="triage_small_llm",
        tool_version=check.version,
        input_sha256=report.archive_sha256,
        output_sha256=_canonical_sha256(raw_result),
        coverage=coverage,
        raw_result=raw_result,
    )


def _materialize_ocr_check(
    *,
    check: OcrDeepReviewCheck,
    report: ReviewReport,
    verification_issues: list[str],
) -> dict[str, Any]:
    ev = check.evidence
    status, outcome, complete, error_code = _map_check_status(check.status, check.reason)

    incomplete_reason = ""
    if error_code in _OCR_DEGRADED_ERROR_CODES:
        incomplete_reason = error_code
    elif check.status is not CheckStatus.SKIPPED:
        if ev.partial:
            incomplete_reason = "ocr_partial"
        elif ev.budget_exhausted:
            incomplete_reason = "ocr_budget_exhausted"
        elif ev.expected_files <= 0 or ev.reviewed_files < ev.expected_files:
            incomplete_reason = "ocr_incomplete_files"
        elif ev.command is None or not ev.model:
            incomplete_reason = "ocr_evidence_incomplete"

    if incomplete_reason and outcome != "degraded":
        if check.status is CheckStatus.COMPLETED:
            verification_issues.append(f"ocr_deep_review_forced_degraded:{incomplete_reason}")
        status = "timed_out" if "timeout" in incomplete_reason else "failed"
        outcome = "degraded"
        complete = False
        error_code = error_code or incomplete_reason
    elif incomplete_reason and outcome == "degraded":
        complete = False
        if status == "succeeded":
            status = "timed_out" if "timeout" in incomplete_reason else "failed"

    coverage = {
        "outcome": outcome,
        "complete": complete,
        "stage_name": "ocr_deep_review",
        "command": ev.command,
        "model": ev.model,
        "prompt_version": ev.prompt_version,
        "expected_files": ev.expected_files,
        "reviewed_files": ev.reviewed_files,
        "partial": ev.partial,
        "budget_exhausted": ev.budget_exhausted,
        "input_tokens": ev.input_tokens,
        "output_tokens": ev.output_tokens,
        "error_code": error_code,
    }
    return _base_run_dict(
        report=report,
        run_type="ocr_deep_review",
        stage_key="ocr_deep_review",
        status=status,
        summary=_check_summary("ocr_deep_review", outcome, error_code),
        error_code=error_code,
        model=ev.model,
        prompt_version=ev.prompt_version,
        tool_name="ocr_deep_review",
        tool_version=check.version,
        input_sha256=report.archive_sha256,
        output_sha256=_canonical_sha256(ev.model_dump(mode="json")),
        coverage=coverage,
        raw_result=ev.model_dump(mode="json"),
    )


def _materialize_pyright_check(
    *,
    check: PyrightTypecheckCheck,
    report: ReviewReport,
) -> dict[str, Any]:
    ev = check.evidence
    status, outcome, complete, error_code = _map_check_status(check.status, check.reason)
    fields = {
        "mode": ev.mode,
        "config_source": ev.config_source,
        "venv_mode": ev.venv_mode,
        "checked_file_count": ev.checked_file_count,
        "error_count": ev.error_count,
        "warning_count": ev.warning_count,
        "information_count": ev.information_count,
        "truncated": ev.truncated,
        "config_warnings": [redact_llm_text(item, maximum=256) for item in ev.config_warnings],
        "outcome": outcome,
        "complete": complete,
        "stage_name": "pyright_typecheck",
        "error_code": error_code,
    }
    coverage = dict(fields)
    raw_result = dict(fields)
    return _base_run_dict(
        report=report,
        run_type="pyright_typecheck",
        stage_key="pyright_typecheck",
        status=status,
        summary=_check_summary("pyright_typecheck", outcome, error_code),
        error_code=error_code,
        tool_name="pyright",
        tool_version=check.version,
        input_sha256=report.archive_sha256,
        output_sha256=_canonical_sha256(raw_result),
        coverage=coverage,
        raw_result=raw_result,
    )


def _materialize_advisory_check(
    *,
    check: AdvisoryCheckResult,
    report: ReviewReport,
) -> dict[str, Any]:
    status, outcome, complete, error_code = _map_check_status(check.status, check.reason)
    raw_result = check.model_dump(mode="json")
    coverage = {
        "advisory_check_id": check.id,
        "stage_name": "advisory",
        "status": check.status.value,
        "outcome": outcome,
        "complete": complete,
        "duration_ms": check.duration_ms,
        "error_code": error_code,
    }
    return _base_run_dict(
        report=report,
        run_type=ReviewRunType.LLM_SUMMARY.value,
        stage_key=f"advisory:{check.id}",
        status=status,
        summary=_check_summary(f"advisory:{check.id}", outcome, error_code),
        error_code=error_code,
        tool_name="external_advisory",
        tool_version=check.version,
        input_sha256=report.archive_sha256,
        output_sha256=_canonical_sha256(raw_result),
        coverage=coverage,
        raw_result=raw_result,
    )


def _materialize_finding(
    *,
    finding: ReportFinding,
    artifact_id: str,
    run: Mapping[str, Any],
    files_by_path: Mapping[str, Mapping[str, Any]],
    egress_events_by_id: Mapping[str, Mapping[str, Any]],
    verification_issues: list[str],
) -> dict[str, Any]:
    source = _CHECK_TO_FINDING_SOURCE[finding.check_id]
    severity = finding.severity.value
    deterministic = False if finding.check_id in _MODEL_CHECK_IDS else bool(finding.deterministic)

    message = redact_llm_text(finding.message, maximum=500)
    suggestion = redact_llm_text(finding.suggestion, maximum=500) if finding.suggestion else ""
    evidence_excerpt = (
        redact_llm_text(finding.evidence_excerpt, maximum=2000) if finding.evidence_excerpt else ""
    )

    file_path = finding.path or ""
    file_id: str | None = None
    verified_file_sha256: str | None = None
    correlation: dict[str, Any] = {}
    metadata: dict[str, Any] = {
        "check_id": finding.check_id.value,
        "external_review": True,
    }

    if file_path:
        file_record = files_by_path.get(file_path)
        if file_record is None:
            verification_issues.append(f"finding_path_not_found:{finding.rule_id}:{file_path}")
            correlation["verification"] = {
                "valid": False,
                "issue": "file_path_not_found",
                "reported_path": file_path,
            }
            metadata["file_verification_issue"] = "file_path_not_found"
        else:
            local_sha = str(file_record.get("sha256") or "").lower()
            line_count = file_record.get("line_count")
            issue_code = ""
            if finding.file_sha256 is not None and finding.file_sha256 != local_sha:
                issue_code = "file_sha256_mismatch"
            elif finding.line_start is not None:
                if finding.line_start < 1 or (
                    finding.line_end is not None and finding.line_end < finding.line_start
                ):
                    issue_code = "line_range_invalid"
                elif isinstance(line_count, int) and (
                    finding.line_start > line_count
                    or (finding.line_end is not None and finding.line_end > line_count)
                ):
                    issue_code = "line_out_of_range"

            if issue_code:
                verification_issues.append(f"finding_{issue_code}:{finding.rule_id}:{file_path}")
                correlation["verification"] = {
                    "valid": False,
                    "issue": issue_code,
                    "reported_path": file_path,
                    "reported_sha256": finding.file_sha256,
                }
                metadata["file_verification_issue"] = issue_code
            else:
                file_id = str(file_record["id"])
                verified_file_sha256 = local_sha or None
                correlation["verification"] = {"valid": True}
    elif finding.file_sha256 is not None:
        verification_issues.append(f"finding_sha256_without_path:{finding.rule_id}")
        correlation["verification"] = {
            "valid": False,
            "issue": "file_sha256_without_path",
            "reported_sha256": finding.file_sha256,
        }
        metadata["file_verification_issue"] = "file_sha256_without_path"

    if finding.rule_id == "PY006":
        deterministic = _is_py006_flow_confirmed(finding, verified_file_sha256)
        severity = "critical" if deterministic else "medium"

    if finding.target is not None:
        metadata["target"] = finding.target.model_dump(mode="json")

    if finding.event_id is not None:
        metadata["event_id"] = finding.event_id
        event_detail = egress_events_by_id.get(finding.event_id)
        if event_detail is not None:
            metadata["egress_event"] = dict(event_detail)
            correlation["egress"] = dict(event_detail)
        else:
            correlation["egress"] = {"event_id": finding.event_id}

    if finding.advisory_id or finding.package_name or finding.package_version:
        dep_info = {
            key: value
            for key, value in {
                "name": finding.package_name,
                "version": finding.package_version,
                "advisory_id": finding.advisory_id,
            }.items()
            if value
        }
        if dep_info:
            metadata["dependency"] = dep_info
            correlation["dependency"] = dep_info

    if finding.check_id is CheckId.PYRIGHT_TYPECHECK:
        severity = "info"
        metadata["advisory_side_check"] = True

    if finding.check_id is CheckId.OSV_DEPENDENCY and finding.dependency_origin:
        metadata["origin"] = finding.dependency_origin
        dependency_correlation = dict(correlation.get("dependency") or {})
        dependency_correlation["origin"] = finding.dependency_origin
        correlation["dependency"] = dependency_correlation
        if finding.dependency_origin == "framework":
            metadata["framework_baseline"] = True

    fingerprint_parts = [
        str(finding.rule_id),
        file_path,
        str(finding.line_start or 0),
        message,
        finding.check_id.value,
    ]
    if finding.target is not None:
        fingerprint_parts.extend([finding.target.name, finding.target.role])
    if finding.check_id is CheckId.OSV_DEPENDENCY:
        fingerprint_parts.extend(
            [
                canonicalize_name(str(finding.package_name or "").strip()),
                str(finding.package_version or ""),
                str(finding.advisory_id or ""),
                str(finding.dependency_origin or "plugin"),
            ]
        )
    fingerprint = hashlib.sha256("\x00".join(fingerprint_parts).encode("utf-8")).hexdigest()

    return {
        "artifact_id": artifact_id,
        "run_id": str(run["id"]),
        "fingerprint": fingerprint,
        "rule_id": finding.rule_id,
        "file_path": file_path,
        "line_start": finding.line_start,
        "line_end": finding.line_end,
        "severity": severity,
        "category": finding.category,
        "message": message,
        "suggestion": suggestion,
        "evidence_excerpt": evidence_excerpt,
        "confidence": finding.confidence,
        "status": "open",
        "source": source,
        "deterministic": deterministic,
        "file_id": file_id,
        "file_sha256": verified_file_sha256,
        "affects_current_release": False,
        "correlation": correlation,
        "metadata": metadata,
    }


def _is_py006_flow_confirmed(finding: ReportFinding, file_sha256: str | None) -> bool:
    """Accept only a file-bound static flow witness for this particular finding."""
    if (
        finding.check_id is not CheckId.STATIC_AST_GRAPH
        or finding.category != "download_and_execute"
        or not file_sha256
        or finding.file_sha256 != file_sha256
        or finding.line_start is None
        or finding.line_end is None
    ):
        return False
    try:
        proof = json.loads(finding.evidence_excerpt)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(proof, dict)
        and proof.get("source") == "response_body"
        and proof.get("sink") == "execution"
        and type(proof.get("source_line")) is int
        and type(proof.get("sink_line")) is int
        and proof["source_line"] == finding.line_start
        and proof["sink_line"] == finding.line_end
    )


def _is_side_or_baseline_finding(finding: Mapping[str, Any]) -> bool:
    meta = _as_mapping(finding.get("metadata"))
    target_info = _as_mapping(meta.get("target"))
    if (
        meta.get("advisory_side_check") is True
        or meta.get("framework_baseline") is True
        or target_info.get("role") == "shadow"
        or target_info.get("name") == SHADOW_STAGE
        or meta.get("stage_key") == SHADOW_STAGE
        or finding.get("stage_key") == SHADOW_STAGE
    ):
        return True
    return is_framework_baseline_dependency_finding(finding)


def _should_replace_finding(previous: Mapping[str, Any], candidate: Mapping[str, Any]) -> bool:
    previous_side = _is_side_or_baseline_finding(previous)
    candidate_side = _is_side_or_baseline_finding(candidate)
    if previous_side != candidate_side:
        return not candidate_side
    previous_rank = (
        risk_rank(str(previous.get("severity") or "info")),
        1 if previous.get("deterministic") else 0,
    )
    candidate_rank = (
        risk_rank(str(candidate.get("severity") or "info")),
        1 if candidate.get("deterministic") else 0,
    )
    return candidate_rank > previous_rank


def _base_run_dict(
    *,
    report: ReviewReport,
    run_type: str,
    stage_key: str,
    status: str,
    summary: str,
    error_code: str,
    tool_name: str,
    tool_version: str,
    input_sha256: str,
    output_sha256: str,
    coverage: dict[str, Any],
    raw_result: dict[str, Any],
    ruleset_version: str = "",
    model: str = "",
    prompt_version: str = "",
    astrbot_version: str = "",
    python_version: str = "",
    platform: str = "",
    dependency_snapshot_sha256: str = "",
    container_image_digest: str = "",
) -> dict[str, Any]:
    run_id = _deterministic_run_id(report.request_id, report.attempt, stage_key)
    idem_key = f"ext:{report.request_id}:{report.attempt}:{stage_key}"
    queued_at = (
        _format_utc(report.started_at)
        if report.started_at is not None
        else _format_utc(report.completed_at or datetime.now(UTC))
    )
    started_at = _format_utc(report.started_at) if report.started_at is not None else None
    completed_at = (
        _format_utc(report.completed_at) if report.completed_at is not None else started_at
    )
    return {
        "id": run_id,
        "artifact_id": report.artifact_id,
        "type": run_type,
        "status": status,
        "attempt": report.attempt,
        "summary": redact_llm_text(summary, maximum=500),
        "error_code": error_code,
        "model": model,
        "ruleset_version": ruleset_version,
        "tool_name": tool_name,
        "tool_version": tool_version,
        "policy_version_id": report.policy_version_id,
        "input_sha256": input_sha256,
        "output_sha256": output_sha256,
        "coverage": coverage,
        "raw_result": raw_result,
        "prompt_version": prompt_version,
        "result_schema_version": report.schema_version,
        "astrbot_version": astrbot_version,
        "python_version": python_version,
        "platform": platform,
        "dependency_snapshot_sha256": dependency_snapshot_sha256,
        "container_image_digest": container_image_digest,
        "queued_at": queued_at,
        "started_at": started_at,
        "completed_at": completed_at,
        "idempotency_key": idem_key,
    }


def _map_check_status(status: CheckStatus, reason: str) -> tuple[str, str, bool, str]:
    if status is CheckStatus.COMPLETED:
        return "succeeded", "completed", True, ""
    if status is CheckStatus.BLOCKED:
        return "succeeded", "blocked", True, reason
    if status is CheckStatus.SKIPPED:
        return "cancelled", "skipped", False, reason
    if status is CheckStatus.DEGRADED:
        run_status = "timed_out" if "timeout" in reason else "failed"
        return run_status, "degraded", False, reason
    run_status = "timed_out" if "timeout" in reason else "failed"
    return run_status, "failed", False, reason


def _is_shadow_run_dict(run: Mapping[str, Any]) -> bool:
    if run.get("tool_name") == SHADOW_TOOL:
        return True
    coverage = _as_mapping(run.get("coverage"))
    raw_result = _as_mapping(run.get("raw_result"))
    stage_name = str(coverage.get("stage_name") or "")
    return (
        stage_name in {SHADOW_STAGE, f"dependency:{SHADOW_STAGE}", "dependency:shadow"}
        or str(coverage.get("target_role") or "") == "shadow"
        or str(raw_result.get("target_role") or "") == "shadow"
    )


def _check_summary(stage_name: str, outcome: str, error_code: str) -> str:
    if outcome == "completed":
        return f"外部审查阶段 {stage_name} 已完成"
    if outcome == "blocked":
        return f"外部审查阶段 {stage_name} 触发阻断：{error_code or 'blocked'}"
    if outcome == "skipped":
        return f"外部审查阶段 {stage_name} 已跳过：{error_code or 'skipped'}"
    if outcome == "degraded":
        return f"外部审查阶段 {stage_name} 已降级：{error_code or 'degraded'}"
    return f"外部审查阶段 {stage_name} 失败：{error_code or 'failed'}"


def _verify_osv_attribution_counts(
    *,
    report: ReviewReport,
    run_lookup: Mapping[tuple[CheckId, str], dict[str, Any]],
    findings: Sequence[Mapping[str, Any]],
    verification_issues: list[str],
) -> None:
    for check in report.checks or ():
        if not isinstance(check, OsvDependencyCheck):
            continue
        run = run_lookup.get((CheckId.OSV_DEPENDENCY, check.target.name))
        if run is None:
            continue
        ev = check.evidence
        run_findings = [
            item for item in findings if str(item.get("run_id") or "") == str(run.get("id") or "")
        ]
        plugin_ids: set[tuple[str, str, str]] = set()
        framework_ids: set[tuple[str, str, str]] = set()
        for item in run_findings:
            meta = _as_mapping(item.get("metadata"))
            dep_info = _as_mapping(meta.get("dependency"))
            package_name = str(item.get("package_name") or dep_info.get("name") or "").strip()
            package_version = str(
                item.get("package_version") or dep_info.get("version") or ""
            ).strip()
            advisory_id = str(item.get("advisory_id") or dep_info.get("advisory_id") or "").strip()
            if not (package_name and package_version and advisory_id):
                continue
            identity = (canonicalize_name(package_name), package_version, advisory_id)
            if is_framework_baseline_dependency_finding(item):
                framework_ids.add(identity)
            else:
                plugin_ids.add(identity)
        distinct_plugin = len(plugin_ids)
        distinct_framework = len(framework_ids)
        distinct_total = len(plugin_ids | framework_ids)
        if not (
            (
                ev.plugin_vulnerability_count is not None
                and ev.plugin_vulnerability_count > distinct_plugin
            )
            or (
                ev.framework_vulnerability_count is not None
                and ev.framework_vulnerability_count > distinct_framework
            )
            or ev.vulnerability_count > distinct_total
        ):
            continue
        issue = f"dependency:{check.target.name}:osv_vulnerability_count_mismatch"
        if issue not in verification_issues:
            verification_issues.append(issue)
        error_code = "osv_vulnerability_count_mismatch"
        coverage = run.get("coverage")
        if isinstance(coverage, dict):
            coverage["integrity_error"] = error_code
            coverage["complete"] = False
            if coverage.get("outcome") == "blocked":
                continue
            coverage["outcome"] = "degraded"
            coverage["error_code"] = error_code
        run["status"] = "failed"
        run["error_code"] = error_code
        run["summary"] = _check_summary(
            str(_as_mapping(coverage).get("stage_name") or "dependency"),
            "degraded",
            error_code,
        )


def _meta_dict(evidence: Any) -> dict[str, Any]:
    meta = getattr(evidence, "meta", None)
    if meta is None:
        return {}
    if isinstance(meta, Mapping):
        return dict(_as_mapping(meta))
    dumped = getattr(meta, "model_dump", None)
    if callable(dumped):
        result = dumped(mode="json")
        return dict(_as_mapping(result))
    return {}


def _deterministic_run_id(request_id: str, attempt: int, stage_key: str) -> str:
    digest = hashlib.sha256(f"{request_id}\x00{attempt}\x00{stage_key}".encode("utf-8")).hexdigest()
    return f"run_{digest[:32]}"


def _canonical_sha256(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _sanitize_version(value: Any) -> str:
    text = str(value or "").strip()[:160]
    if text and _VERSION_RE.fullmatch(text):
        return text
    return ""


def _sanitize_reason(value: Any) -> str:
    text = str(value or "").strip().lower()[:96]
    if text and _REASON_RE.fullmatch(text):
        return text
    return ""


__all__ = [
    "MaterializedReviewEvidence",
    "TRANSIENT_RETRYABLE_ERROR_CODES",
    "heartbeat_to_worker_payload",
    "materialize_review_report",
    "project_external_review_status",
]
