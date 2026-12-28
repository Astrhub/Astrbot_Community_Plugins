from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .metadata_runtime import (
    MINIMUM_STAGE,
    SHADOW_STAGE,
    SHADOW_TOOL,
    precheck_selection,
    runtime_units,
)
from .models import (
    FindingSeverity,
    ReviewStatus,
    is_framework_baseline_dependency_finding,
    risk_rank,
)
from .policy import (
    ReviewPolicyStage,
    ReviewPolicyV1,
    ToolFailureAction,
    is_declaration_free_policy,
)
from .publication import reviewed_package_version

_DETERMINISTIC_GATE_TYPES = {
    ReviewPolicyStage.STATIC.value,
    ReviewPolicyStage.DIFF.value,
    ReviewPolicyStage.IMPORT_GRAPH.value,
    ReviewPolicyStage.RUNTIME.value,
    ReviewPolicyStage.CLAMAV.value,
    ReviewPolicyStage.YARA.value,
    ReviewPolicyStage.DEPENDENCY.value,
    ReviewPolicyStage.ARCHIVE_VERIFY.value,
    ReviewPolicyStage.EGRESS_OBSERVATION.value,
}
_INCREMENTAL_SCOPE_STAGES = {
    ReviewPolicyStage.DIFF.value,
    ReviewPolicyStage.IMPORT_GRAPH.value,
}
_SHADOW_STAGE_NAMES = frozenset(
    {
        SHADOW_STAGE,
        f"dependency:{SHADOW_STAGE}",
        "dependency:shadow",
    }
)


class RouteKind(StrEnum):
    AUTO_REJECT = "auto_reject"
    MANUAL_REVIEW = "manual_review"
    AUTO_APPROVE = "auto_approve"


@dataclass(frozen=True, slots=True)
class RoutingUnitResult:
    name: str
    run_type: str
    run_id: str
    status: str
    outcome: str
    complete: bool
    tool_name: str
    tool_version: str
    error_code: str

    def audit_value(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "run_type": self.run_type,
            "run_id": self.run_id,
            "status": self.status,
            "outcome": self.outcome,
            "complete": self.complete,
            "tool_name": self.tool_name,
            "tool_version": self.tool_version,
            "error_code": self.error_code,
        }


@dataclass(frozen=True, slots=True)
class RoutingEvaluation:
    kind: RouteKind
    target_status: str
    reason_codes: tuple[str, ...]
    summary: str
    risk_level: str
    complete: bool
    version_match: bool
    input_run_ids: tuple[str, ...]
    input_fingerprints: tuple[str, ...]
    coverage_sha256: str
    coverage: Mapping[str, Any]


class RoutingEvaluator:
    def evaluate(
        self,
        *,
        artifact: Mapping[str, Any],
        policy: ReviewPolicyV1,
        runs: Sequence[Mapping[str, Any]],
        findings: Sequence[Mapping[str, Any]],
        auto_approve_enabled: bool = True,
    ) -> RoutingEvaluation:
        policy_id = str(artifact.get("policy_version_id") or "")
        if not policy_id:
            raise ValueError("review_policy_unavailable")
        current_runs = [
            item
            for item in runs
            if str(item.get("policy_version_id") or "") == policy_id
            and not _is_shadow_run(item)
            and not _is_pyright_side_run(item)
        ]
        current_run_ids = {str(item.get("id") or "") for item in current_runs}
        selection = precheck_selection(current_runs, policy_id)
        declaration_free = is_declaration_free_policy(policy)
        units, missing = _required_unit_results(
            policy, current_runs, selection, declaration_free=declaration_free
        )
        open_findings = [
            item
            for item in findings
            if str(item.get("status") or "open") == "open"
            and str(item.get("run_id") or "") in current_run_ids
        ]
        open_findings.sort(
            key=lambda item: (
                -risk_rank(str(item.get("severity") or FindingSeverity.INFO.value)),
                str(item.get("fingerprint") or ""),
            )
        )
        fingerprints = tuple(
            sorted(
                {
                    str(item.get("fingerprint") or "")
                    for item in open_findings
                    if str(item.get("fingerprint") or "")
                }
            )
        )

        ocr_authorized_skip, ocr_unauthorized_skip, optional_ocr_unit = _evaluate_optional_ocr(
            policy=policy,
            units=units,
            missing=missing,
            current_runs=current_runs,
            open_findings=open_findings,
            declaration_free=declaration_free,
        )
        effective_units = units
        if optional_ocr_unit is not None and not any(
            item.run_type == ReviewPolicyStage.OCR_DEEP_REVIEW.value for item in units
        ):
            effective_units = tuple(sorted((*units, optional_ocr_unit), key=lambda item: item.name))

        input_run_ids = tuple(sorted({item.run_id for item in effective_units if item.run_id}))
        version_match = _version_match(artifact)
        degraded = [
            item
            for item in effective_units
            if (item.status != "succeeded" or item.outcome in {"degraded", "failed", "skipped"})
            and not (
                ocr_authorized_skip
                and item.run_type == ReviewPolicyStage.OCR_DEEP_REVIEW.value
                and item.outcome == "skipped"
            )
        ]
        blocked = [item for item in effective_units if item.outcome == "blocked"]
        deterministic_degraded = [
            item for item in degraded if item.run_type in _DETERMINISTIC_GATE_TYPES
        ]
        platform_unverified = any(
            u.name == MINIMUM_STAGE and u.outcome == "degraded" for u in effective_units
        )
        if platform_unverified:
            # A synthetic skip is not an independent tool failure when all its causes trace to runtime.
            exempt = {"runtime"}
            by_id = {r.get("id"): r for r in current_runs}
            downstream = {
                u.run_type: set((by_id[u.run_id].get("coverage") or {}).get("upstream") or {})
                for u in effective_units
                if u.outcome == "skipped"
                and (by_id.get(u.run_id, {}).get("coverage") or {}).get("synthetic")
            }
            while causes := {
                stage
                for stage, upstream in downstream.items()
                if stage not in exempt and upstream and upstream <= exempt
            }:
                exempt.update(causes)
            deterministic_degraded = [u for u in deterministic_degraded if u.run_type not in exempt]
        advisory_degraded = [
            item for item in degraded if item.run_type not in _DETERMINISTIC_GATE_TYPES
        ]
        deterministic_blocked = [
            item for item in blocked if item.run_type in _DETERMINISTIC_GATE_TYPES
        ]
        advisory_blocked = [
            item for item in blocked if item.run_type not in _DETERMINISTIC_GATE_TYPES
        ]
        incomplete = [
            item
            for item in effective_units
            if not item.complete
            and item not in degraded
            and item not in blocked
            and not (
                ocr_authorized_skip
                and item.run_type == ReviewPolicyStage.OCR_DEEP_REVIEW.value
                and item.outcome == "skipped"
            )
            and (policy.llm.enabled or item.run_type not in _INCREMENTAL_SCOPE_STAGES)
        ]
        deterministic_blockers = [
            item
            for item in open_findings
            if bool(item.get("deterministic"))
            and not is_framework_baseline_dependency_finding(item)
            and risk_rank(str(item.get("severity") or "info"))
            >= risk_rank(policy.routing.deterministic_reject_at.value)
        ]
        manual_findings = [
            item
            for item in open_findings
            if not is_framework_baseline_dependency_finding(item)
            and risk_rank(str(item.get("severity") or "info"))
            >= risk_rank(policy.routing.manual_review_at.value)
        ]
        risk_level = _highest_finding_risk(open_findings)
        complete = (
            not missing
            and not degraded
            and not blocked
            and not incomplete
            and not ocr_unauthorized_skip
        )

        if deterministic_blockers or deterministic_blocked:
            kind = RouteKind.AUTO_REJECT
            reasons = _reasons(
                "deterministic_finding_reject"
                if deterministic_blockers
                else "required_stage_blocked"
            )
        elif (
            deterministic_degraded
            and policy.routing.degraded_action is ToolFailureAction.FAIL_CLOSED
        ):
            kind = RouteKind.AUTO_REJECT
            reasons = _reasons("required_stage_degraded", "policy_fail_closed")
        elif (
            missing
            or degraded
            or advisory_blocked
            or incomplete
            or ocr_unauthorized_skip
            or not version_match
            or manual_findings
        ):
            kind = RouteKind.MANUAL_REVIEW
            reasons = _reasons(
                "runtime_platform_unverified" if platform_unverified else "",
                "required_stage_missing" if missing else "",
                "required_stage_degraded" if degraded else "",
                "advisory_stage_degraded" if advisory_degraded else "",
                "advisory_stage_blocked" if advisory_blocked else "",
                "required_stage_incomplete" if incomplete else "",
                "ocr_skip_unauthorized" if ocr_unauthorized_skip else "",
                "artifact_review_version_mismatch" if not version_match else "",
                "finding_requires_manual_review" if manual_findings else "",
            )
        elif not auto_approve_enabled or (not declaration_free and not policy.routing.auto_approve):
            kind = RouteKind.MANUAL_REVIEW
            reasons = ("auto_approve_disabled",)
        else:
            kind = RouteKind.AUTO_APPROVE
            reasons = ("all_auto_approve_gates_passed",)

        target_status = {
            RouteKind.AUTO_REJECT: ReviewStatus.REJECTED.value,
            RouteKind.MANUAL_REVIEW: ReviewStatus.PENDING_REVIEW.value,
            RouteKind.AUTO_APPROVE: ReviewStatus.APPROVED.value,
        }[kind]
        audit = {
            "schema_version": "1",
            "policy_version_id": policy_id,
            "route": kind.value,
            "target_status": target_status,
            "reason_codes": list(reasons),
            "risk_level": risk_level,
            "complete": complete,
            "version_match": version_match,
            "required_units": [item.audit_value() for item in effective_units],
            "missing_units": list(missing),
            "input_run_ids": list(input_run_ids),
            "input_fingerprints": list(fingerprints),
            "finding_summary": {
                "open_count": len(open_findings),
                "manual_count": len(manual_findings),
                "deterministic_blocker_count": len(deterministic_blockers),
                "framework_baseline_count": sum(
                    1 for item in open_findings if is_framework_baseline_dependency_finding(item)
                ),
                "advisory_degraded_count": len(advisory_degraded),
                "advisory_blocked_count": len(advisory_blocked),
            },
        }
        if policy.metadata_runtime and policy.metadata_runtime.mode == "minimum":
            audit["runtime_selection"] = selection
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
            kind=kind,
            target_status=target_status,
            reason_codes=reasons,
            summary=_summary(kind, reasons),
            risk_level=risk_level,
            complete=complete,
            version_match=version_match,
            input_run_ids=input_run_ids,
            input_fingerprints=fingerprints,
            coverage_sha256=coverage_sha256,
            coverage=coverage,
        )


def _is_pyright_side_run(run: Mapping[str, Any]) -> bool:
    return str(run.get("type") or "") == "pyright_typecheck"


def _is_shadow_run(run: Mapping[str, Any]) -> bool:
    if run.get("tool_name") == SHADOW_TOOL:
        return True
    coverage = run.get("coverage") if isinstance(run.get("coverage"), Mapping) else {}
    raw_result = run.get("raw_result") if isinstance(run.get("raw_result"), Mapping) else {}
    stage_name = str(coverage.get("stage_name") or "")
    if stage_name in _SHADOW_STAGE_NAMES:
        return True
    return (
        str(coverage.get("target_role") or "") == "shadow"
        or str(raw_result.get("target_role") or "") == "shadow"
    )


def _required_unit_results(
    policy: ReviewPolicyV1,
    runs: Sequence[Mapping[str, Any]],
    selection: Mapping[str, Any],
    *,
    declaration_free: bool = False,
) -> tuple[tuple[RoutingUnitResult, ...], tuple[str, ...]]:
    if declaration_free:
        return _declaration_free_unit_results(policy, runs)
    official_targets = runtime_units(policy, selection)
    expected: list[tuple[str, str, str, str, str]] = []
    for stage in policy.external_stages:
        if stage is ReviewPolicyStage.RUNTIME:
            expected.extend(
                (
                    target.name,
                    ReviewPolicyStage.RUNTIME.value,
                    target.astrbot,
                    target.python,
                    target.name,
                )
                for target in official_targets
            )
        elif stage is ReviewPolicyStage.DEPENDENCY and official_targets:
            expected.extend(
                (
                    f"dependency:{target.name}",
                    ReviewPolicyStage.DEPENDENCY.value,
                    target.astrbot,
                    target.python,
                    target.name,
                )
                for target in official_targets
            )
        else:
            expected.append((stage.value, stage.value, "", "", ""))

    runtime_runs_by_target: dict[str, Mapping[str, Any]] = {}
    values: list[RoutingUnitResult] = []
    missing: list[str] = []

    for stage_name, run_type, astrbot_version, python_version, target_stage in expected:
        if run_type != ReviewPolicyStage.RUNTIME.value:
            continue
        run = _latest_unit_run(
            runs,
            stage_name,
            run_type,
            astrbot_version=astrbot_version,
            python_version=python_version,
            target_stage=target_stage,
        )
        if run is None or not _runtime_minimum_valid(stage_name, run, selection):
            missing.append(stage_name)
            continue
        runtime_runs_by_target[target_stage] = run
        values.append(_build_unit_result(stage_name, run_type, run))

    for stage_name, run_type, astrbot_version, python_version, target_stage in expected:
        if run_type == ReviewPolicyStage.RUNTIME.value:
            continue
        run = _latest_unit_run(
            runs,
            stage_name,
            run_type,
            astrbot_version=astrbot_version,
            python_version=python_version,
            target_stage=target_stage,
        )
        if run is None:
            missing.append(stage_name)
            continue
        unit = _build_unit_result(stage_name, run_type, run)
        if run_type == ReviewPolicyStage.DEPENDENCY.value and target_stage:
            unit = _verify_paired_dependency_unit(
                unit,
                dep_run=run,
                runtime_run=runtime_runs_by_target.get(target_stage),
            )
        values.append(unit)

    values.sort(key=lambda item: item.name)
    return tuple(values), tuple(sorted(missing))


def _declaration_free_unit_results(
    policy: ReviewPolicyV1,
    runs: Sequence[Mapping[str, Any]],
) -> tuple[tuple[RoutingUnitResult, ...], tuple[str, ...]]:
    """Collect baseline required units plus every non-shadow, non-pyright external check run."""
    values: list[RoutingUnitResult] = []
    missing: list[str] = []
    seen_keys: set[tuple[str, str]] = set()

    for stage in policy.external_stages:
        stage_name = stage.value
        run = _latest_unit_run(runs, stage_name, stage_name)
        if run is None:
            missing.append(stage_name)
            continue
        seen_keys.add((stage_name, stage_name))
        values.append(_build_unit_result(stage_name, stage_name, run))

    runtime_runs_by_target: dict[str, Mapping[str, Any]] = {}
    latest_extra_by_key: dict[tuple[str, str], Mapping[str, Any]] = {}
    for run in runs:
        run_type = str(run.get("type") or "")
        if run_type in {"precheck", "routing", "pyright_typecheck"}:
            continue
        coverage = run.get("coverage") if isinstance(run.get("coverage"), Mapping) else {}
        stage_name = str(coverage.get("stage_name") or run_type)
        key = (run_type, stage_name)
        if key in seen_keys:
            continue
        latest_extra_by_key[key] = run

    for (run_type, stage_name), run in latest_extra_by_key.items():
        if run_type != ReviewPolicyStage.RUNTIME.value:
            continue
        coverage = run.get("coverage") if isinstance(run.get("coverage"), Mapping) else {}
        target_stage = str(coverage.get("target_stage_name") or stage_name)
        runtime_runs_by_target[target_stage] = run
        values.append(_build_unit_result(stage_name, run_type, run))

    for (run_type, stage_name), run in latest_extra_by_key.items():
        if run_type == ReviewPolicyStage.RUNTIME.value:
            continue
        unit = _build_unit_result(stage_name, run_type, run)
        if run_type == ReviewPolicyStage.DEPENDENCY.value:
            coverage = run.get("coverage") if isinstance(run.get("coverage"), Mapping) else {}
            target_stage = str(coverage.get("target_stage_name") or "")
            if target_stage:
                unit = _verify_paired_dependency_unit(
                    unit,
                    dep_run=run,
                    runtime_run=runtime_runs_by_target.get(target_stage),
                )
        values.append(unit)

    values.sort(key=lambda item: item.name)
    return tuple(values), tuple(sorted(missing))


def _runtime_minimum_valid(
    stage_name: str,
    run: Mapping[str, Any],
    selection: Mapping[str, Any],
) -> bool:
    if stage_name != MINIMUM_STAGE or run.get("status") != "succeeded":
        return True
    coverage = run.get("coverage") if isinstance(run.get("coverage"), Mapping) else {}
    raw_result = run.get("raw_result") if isinstance(run.get("raw_result"), Mapping) else {}
    return bool(
        selection.get("target")
        and coverage.get("stage_name") == MINIMUM_STAGE
        and run.get("container_image_digest") == selection.get("image_digest")
        and raw_result.get("result_valid") is True
    )


def _build_unit_result(
    stage_name: str,
    run_type: str,
    run: Mapping[str, Any],
) -> RoutingUnitResult:
    coverage = run.get("coverage") if isinstance(run.get("coverage"), Mapping) else {}
    outcome = str(coverage.get("outcome") or "")
    status = str(run.get("status") or "")
    resolved_outcome = outcome or ("completed" if status == "succeeded" else "failed")
    complete = bool(
        status == "succeeded"
        and resolved_outcome == "completed"
        and coverage.get("complete", True) is not False
    )
    return RoutingUnitResult(
        name=stage_name,
        run_type=run_type,
        run_id=str(run.get("id") or ""),
        status=status,
        outcome=resolved_outcome,
        complete=complete,
        tool_name=str(run.get("tool_name") or ""),
        tool_version=str(run.get("tool_version") or ""),
        error_code=str(run.get("error_code") or coverage.get("error_code") or ""),
    )


def _verify_paired_dependency_unit(
    unit: RoutingUnitResult,
    *,
    dep_run: Mapping[str, Any],
    runtime_run: Mapping[str, Any] | None,
) -> RoutingUnitResult:
    if unit.status != "succeeded" or unit.outcome != "completed":
        return unit
    if runtime_run is None or str(runtime_run.get("status") or "") != "succeeded":
        return RoutingUnitResult(
            name=unit.name,
            run_type=unit.run_type,
            run_id=unit.run_id,
            status=unit.status,
            outcome="degraded",
            complete=False,
            tool_name=unit.tool_name,
            tool_version=unit.tool_version,
            error_code="dependency_runtime_pair_missing",
        )
    dep_sbom = _extract_sbom_sha256(dep_run)
    rt_sbom = _extract_sbom_sha256(runtime_run)
    if not dep_sbom or dep_sbom != rt_sbom:
        return RoutingUnitResult(
            name=unit.name,
            run_type=unit.run_type,
            run_id=unit.run_id,
            status=unit.status,
            outcome="degraded",
            complete=False,
            tool_name=unit.tool_name,
            tool_version=unit.tool_version,
            error_code=(
                "dependency_sbom_mismatch" if dep_sbom and rt_sbom else "dependency_sbom_missing"
            ),
        )
    return unit


def _extract_sbom_sha256(run: Mapping[str, Any]) -> str:
    coverage = run.get("coverage") if isinstance(run.get("coverage"), Mapping) else {}
    raw_result = run.get("raw_result") if isinstance(run.get("raw_result"), Mapping) else {}
    for candidate in (
        coverage.get("sbom_sha256"),
        raw_result.get("sbom_sha256"),
        run.get("dependency_snapshot_sha256"),
    ):
        value = str(candidate or "").strip().lower()
        if value:
            return value
    return ""


def _latest_unit_run(
    runs: Sequence[Mapping[str, Any]],
    stage_name: str,
    run_type: str,
    *,
    astrbot_version: str = "",
    python_version: str = "",
    target_stage: str = "",
) -> Mapping[str, Any] | None:
    if run_type == ReviewPolicyStage.DEPENDENCY.value and target_stage:
        return _latest_paired_dependency_run(
            runs,
            stage_name=stage_name,
            target_stage=target_stage,
            astrbot_version=astrbot_version,
            python_version=python_version,
        )
    for run in reversed(runs):
        if str(run.get("type") or "") != run_type:
            continue
        if run_type == ReviewPolicyStage.RUNTIME.value:
            if (
                stage_name == MINIMUM_STAGE
                and (run.get("coverage") or {}).get("stage_name") != stage_name
            ):
                continue
            if (
                str(run.get("astrbot_version") or "") != astrbot_version
                or str(run.get("python_version") or "") != python_version
            ):
                continue
            return run
        coverage = run.get("coverage") if isinstance(run.get("coverage"), Mapping) else {}
        if str(coverage.get("stage_name") or run.get("type") or "") == stage_name:
            return run
    return None


def _latest_paired_dependency_run(
    runs: Sequence[Mapping[str, Any]],
    *,
    stage_name: str,
    target_stage: str,
    astrbot_version: str,
    python_version: str,
) -> Mapping[str, Any] | None:
    accepted_stage_names = {stage_name}
    if target_stage == MINIMUM_STAGE:
        accepted_stage_names.add("dependency:minimum")
    else:
        accepted_stage_names.add(ReviewPolicyStage.DEPENDENCY.value)

    for run in reversed(runs):
        if str(run.get("type") or "") != ReviewPolicyStage.DEPENDENCY.value:
            continue
        run_astrbot = str(run.get("astrbot_version") or "")
        run_python = str(run.get("python_version") or "")
        if not (run_astrbot or run_python):
            continue
        if run_astrbot != astrbot_version or run_python != python_version:
            continue
        coverage = run.get("coverage") if isinstance(run.get("coverage"), Mapping) else {}
        run_stage = str(coverage.get("stage_name") or ReviewPolicyStage.DEPENDENCY.value)
        run_target_stage = str(coverage.get("target_stage_name") or "")
        if target_stage == MINIMUM_STAGE and (
            run_stage not in accepted_stage_names and run_target_stage != MINIMUM_STAGE
        ):
            continue
        if run_stage in accepted_stage_names or run_target_stage == target_stage:
            return run

    # Allow legacy aggregated or synthetic-skipped dependency runs only when no per-target run exists.
    has_targeted_dependency = any(
        str(run.get("type") or "") == ReviewPolicyStage.DEPENDENCY.value
        and (run.get("astrbot_version") or run.get("python_version"))
        for run in runs
    )
    if has_targeted_dependency:
        return None

    for run in reversed(runs):
        if str(run.get("type") or "") != ReviewPolicyStage.DEPENDENCY.value:
            continue
        coverage = run.get("coverage") if isinstance(run.get("coverage"), Mapping) else {}
        if coverage.get("synthetic") is True and coverage.get("outcome") == "skipped":
            return run
        raw_result = run.get("raw_result") if isinstance(run.get("raw_result"), Mapping) else {}
        targets = raw_result.get("runtime_targets")
        if isinstance(targets, Sequence) and not isinstance(targets, (str, bytes)):
            if any(
                isinstance(item, Mapping)
                and str(item.get("astrbot_version") or item.get("astrbot") or "") == astrbot_version
                and str(item.get("python_version") or item.get("python") or "") == python_version
                for item in targets
            ):
                return run
    return None


def _evaluate_optional_ocr(
    *,
    policy: ReviewPolicyV1,
    units: Sequence[RoutingUnitResult],
    missing: Sequence[str],
    current_runs: Sequence[Mapping[str, Any]],
    open_findings: Sequence[Mapping[str, Any]],
    declaration_free: bool = False,
) -> tuple[bool, bool, RoutingUnitResult | None]:
    if not declaration_free and (policy.ocr is None or policy.ocr.mode != "optional"):
        return False, False, None

    ocr_run = _latest_unit_run(
        current_runs,
        ReviewPolicyStage.OCR_DEEP_REVIEW.value,
        ReviewPolicyStage.OCR_DEEP_REVIEW.value,
    )
    if ocr_run is None:
        return False, False, None

    ocr_unit = _build_unit_result(
        ReviewPolicyStage.OCR_DEEP_REVIEW.value,
        ReviewPolicyStage.OCR_DEEP_REVIEW.value,
        ocr_run,
    )
    if ocr_unit.outcome != "skipped":
        return False, False, ocr_unit

    min_skip_confidence = policy.ocr.min_skip_confidence if policy.ocr is not None else 0.95

    other_missing = [item for item in missing if item != ReviewPolicyStage.OCR_DEEP_REVIEW.value]
    other_units = [
        item for item in units if item.run_type != ReviewPolicyStage.OCR_DEEP_REVIEW.value
    ]
    other_complete = not other_missing and all(
        item.status == "succeeded"
        and item.outcome == "completed"
        and (
            item.complete or (not policy.llm.enabled and item.run_type in _INCREMENTAL_SCOPE_STAGES)
        )
        for item in other_units
    )

    decision_run = _latest_unit_run(
        current_runs,
        ReviewPolicyStage.DECISION_MODEL.value,
        ReviewPolicyStage.DECISION_MODEL.value,
    )
    triage_run = _latest_unit_run(
        current_runs,
        ReviewPolicyStage.TRIAGE_SMALL_LLM.value,
        ReviewPolicyStage.TRIAGE_SMALL_LLM.value,
    )
    router_run = decision_run or triage_run
    router_run_id = str((router_run or {}).get("id") or "")
    router_complete = False
    router_confidence: float | None = None
    router_suspicious = False
    router_needs_ocr: bool | None = None
    router_probability: float | None = None
    if decision_run is not None:
        decision_unit = _build_unit_result(
            ReviewPolicyStage.DECISION_MODEL.value,
            ReviewPolicyStage.DECISION_MODEL.value,
            decision_run,
        )
        router_complete = (
            decision_unit.status == "succeeded"
            and decision_unit.outcome == "completed"
            and decision_unit.complete
        )
        coverage = (
            decision_run.get("coverage")
            if isinstance(decision_run.get("coverage"), Mapping)
            else {}
        )
        raw_result = (
            decision_run.get("raw_result")
            if isinstance(decision_run.get("raw_result"), Mapping)
            else {}
        )
        router_needs_ocr = raw_result.get("needs_ocr", coverage.get("needs_ocr"))
        raw_probability = raw_result.get(
            "needs_ocr_probability", coverage.get("needs_ocr_probability")
        )
        raw_confidence = raw_result.get("confidence", coverage.get("confidence"))
        if isinstance(raw_probability, (int, float)) and not isinstance(raw_probability, bool):
            router_probability = float(raw_probability) if math.isfinite(raw_probability) else None
        if isinstance(raw_confidence, (int, float)) and not isinstance(raw_confidence, bool):
            router_confidence = float(raw_confidence) if math.isfinite(raw_confidence) else None
        router_suspicious = router_needs_ocr is True or bool(raw_result.get("suspicious"))
    elif triage_run is not None:
        triage_unit = _build_unit_result(
            ReviewPolicyStage.TRIAGE_SMALL_LLM.value,
            ReviewPolicyStage.TRIAGE_SMALL_LLM.value,
            triage_run,
        )
        router_complete = (
            triage_unit.status == "succeeded"
            and triage_unit.outcome == "completed"
            and triage_unit.complete
        )
        router_confidence, router_suspicious = _triage_confidence(triage_run, open_findings)

    has_blocking_or_risk_findings = any(
        not is_framework_baseline_dependency_finding(item)
        and (
            str(item.get("run_id") or "") != router_run_id
            or str(item.get("severity") or FindingSeverity.INFO.value) != FindingSeverity.INFO.value
        )
        for item in open_findings
    )

    if decision_run is not None:
        route_authorized = (
            router_needs_ocr is False
            and router_probability is not None
            and router_probability < 0.5
            and 1.0 - router_probability >= min_skip_confidence
        )
    else:
        route_authorized = not router_suspicious

    authorized = (
        other_complete
        and not has_blocking_or_risk_findings
        and router_complete
        and route_authorized
        and router_confidence is not None
        and router_confidence >= min_skip_confidence
    )
    return authorized, not authorized, ocr_unit


def _triage_confidence(
    triage_run: Mapping[str, Any],
    open_findings: Sequence[Mapping[str, Any]],
) -> tuple[float | None, bool]:
    coverage = triage_run.get("coverage") if isinstance(triage_run.get("coverage"), Mapping) else {}
    raw_result = (
        triage_run.get("raw_result") if isinstance(triage_run.get("raw_result"), Mapping) else {}
    )
    suspicious = bool(raw_result.get("suspicious") or coverage.get("suspicious"))
    for container in (raw_result, coverage):
        value = container.get("confidence")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return float(value), suspicious
    triage_run_id = str(triage_run.get("id") or "")
    for item in open_findings:
        if str(item.get("run_id") or "") != triage_run_id:
            continue
        if str(item.get("severity") or "") != FindingSeverity.INFO.value:
            continue
        value = item.get("confidence")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return float(value), suspicious
    return None, suspicious


def _version_match(artifact: Mapping[str, Any]) -> bool:
    try:
        reviewed_package_version(artifact)
        return True
    except ValueError:
        return False


def _highest_finding_risk(findings: Sequence[Mapping[str, Any]]) -> str:
    severity = max(
        (
            str(item.get("severity") or FindingSeverity.INFO.value)
            for item in findings
            if not is_framework_baseline_dependency_finding(item)
        ),
        key=risk_rank,
        default=FindingSeverity.INFO.value,
    )
    return "none" if severity == FindingSeverity.INFO.value else severity


def _reasons(*values: str) -> tuple[str, ...]:
    return tuple(value for value in values if value)


def _summary(kind: RouteKind, reasons: Sequence[str]) -> str:
    label = {
        RouteKind.AUTO_REJECT: "确定性门禁拒绝候选版本",
        RouteKind.MANUAL_REVIEW: "候选版本需要人工复核",
        RouteKind.AUTO_APPROVE: "候选版本满足自动通过门禁",
    }[kind]
    return f"{label}：{', '.join(reasons)}"


__all__ = [
    "RouteKind",
    "RoutingEvaluation",
    "RoutingEvaluator",
    "RoutingUnitResult",
    "is_framework_baseline_dependency_finding",
]
