from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.artifacts.models import ArtifactStateError, ReviewStatus
from app.artifacts.policy import ReviewPolicyV1, review_policy_sha256
from app.artifacts.repository import InMemoryArtifactRepository
from app.artifacts.routing_evaluator import RouteKind, RoutingEvaluation, RoutingEvaluator
from app.artifacts.stages import RoutingStage, StageContext, StageOutcomeKind
from app.artifacts.storage import LocalArtifactStorage
from app.store import InMemoryMarketStore

pytestmark = pytest.mark.unit

POLICY_ID = "policy-routing-v1"
SBOM_SHA = "e" * 64


def _policy(
    *,
    auto_approve: bool = False,
    degraded_action: str = "manual_review",
    reject_at: str = "critical",
    required_stages: list[str] | None = None,
    dependency_enabled: bool = False,
    egress_enabled: bool = False,
    ocr_mode: str | None = None,
    min_skip_confidence: float = 0.95,
) -> ReviewPolicyV1:
    stages = list(required_stages or ["static", "runtime"])
    payload: dict[str, Any] = {
        "schema_version": "1",
        "required_stages": stages,
        "runtime_targets": (
            [{"astrbot": "4.26.5", "python": "3.12"}] if "runtime" in stages else []
        ),
        "limits": {
            "cpu": 1,
            "memory_mb": 768,
            "pids": 128,
            "timeout_seconds": 120,
        },
        "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
        "llm": {"enabled": False},
        "malware": {"clamav": False},
        "dependency": {"enabled": dependency_enabled or ("dependency" in stages)},
        "routing": {
            "auto_approve": auto_approve,
            "manual_review_at": "medium",
            "deterministic_reject_at": reject_at,
            "degraded_action": degraded_action,
            "require_complete_coverage": True,
        },
    }
    if egress_enabled or "egress_observation" in stages:
        payload["egress_observation"] = {"enabled": True}
    if ocr_mode is not None:
        payload["ocr"] = {"mode": ocr_mode, "min_skip_confidence": min_skip_confidence}
    return ReviewPolicyV1.model_validate(payload)


def _artifact(**updates: Any) -> dict[str, Any]:
    value = {
        "id": "artifact-routing-v1",
        "plugin_id": "astrbot_plugin_demo",
        "version": "v1.0.0",
        "normalized_version": "1.0.0",
        "repo_version": "v2.0.0",
        "archive_sha256": "a" * 64,
        "tree_sha256": "b" * 64,
        "policy_version_id": POLICY_ID,
        "review_status": ReviewStatus.SCANNING.value,
        "risk_level": "none",
    }
    value.update(updates)
    return value


def _runs() -> list[dict[str, Any]]:
    return [
        {
            "id": "run-static",
            "artifact_id": "artifact-routing-v1",
            "type": "static",
            "status": "succeeded",
            "tool_name": "static",
            "tool_version": "static-v3",
            "policy_version_id": POLICY_ID,
            "coverage": {
                "outcome": "completed",
                "stage_name": "static",
                "complete": True,
                "risk_level": "none",
            },
        },
        {
            "id": "run-runtime",
            "artifact_id": "artifact-routing-v1",
            "type": "runtime",
            "status": "succeeded",
            "tool_name": "runtime-runner",
            "tool_version": "probe-1.4.0",
            "policy_version_id": POLICY_ID,
            "astrbot_version": "4.26.5",
            "python_version": "3.12",
            "dependency_snapshot_sha256": SBOM_SHA,
            "coverage": {
                "outcome": "completed",
                "stage_name": "runtime:4.26.5:python-3.12",
                "sbom_sha256": SBOM_SHA,
                "complete": True,
            },
        },
        _dependency_run(),
    ]


def _dependency_run(
    *,
    run_id: str = "run-dependency",
    astrbot: str = "4.26.5",
    python: str = "3.12",
    sbom_sha256: str = SBOM_SHA,
) -> dict[str, Any]:
    return {
        "id": run_id,
        "artifact_id": "artifact-routing-v1",
        "type": "dependency",
        "status": "succeeded",
        "tool_name": "osv-dependency",
        "tool_version": "osv-0.9",
        "policy_version_id": POLICY_ID,
        "astrbot_version": astrbot,
        "python_version": python,
        "dependency_snapshot_sha256": sbom_sha256,
        "coverage": {
            "outcome": "completed",
            "stage_name": f"dependency:runtime:{astrbot}:python-{python}",
            "target_stage_name": f"runtime:{astrbot}:python-{python}",
            "sbom_sha256": sbom_sha256,
            "complete": True,
        },
    }


def _finding(
    *,
    severity: str,
    deterministic: bool,
    source: str,
    fingerprint: str = "finding-risk",
    run_id: str = "",
) -> dict[str, Any]:
    return {
        "id": f"id-{fingerprint}",
        "artifact_id": "artifact-routing-v1",
        "run_id": run_id or ("run-static" if deterministic else "run-triage"),
        "fingerprint": fingerprint,
        "severity": severity,
        "status": "open",
        "source": source,
        "deterministic": deterministic,
        "message": "Review risk",
    }


def _evaluate(
    *,
    policy: ReviewPolicyV1 | None = None,
    artifact: dict[str, Any] | None = None,
    runs: list[dict[str, Any]] | None = None,
    findings: list[dict[str, Any]] | None = None,
) -> RoutingEvaluation:
    return RoutingEvaluator().evaluate(
        artifact=artifact or _artifact(),
        policy=policy or _policy(),
        runs=runs or _runs(),
        findings=findings or [],
    )


def test_clean_result_still_requires_manual_review_when_auto_approve_is_disabled() -> None:
    result = _evaluate()

    assert result.kind is RouteKind.MANUAL_REVIEW
    assert result.target_status == ReviewStatus.PENDING_REVIEW.value
    assert "auto_approve_disabled" in result.reason_codes
    assert result.input_run_ids == ("run-dependency", "run-runtime", "run-static")
    assert len(result.coverage_sha256) == 64


def test_external_runtime_requires_matching_osv_even_with_dependency_disabled() -> None:
    policy = _policy(auto_approve=True)
    runs = _runs()[:2]
    assert _evaluate(policy=policy, runs=runs).kind is RouteKind.MANUAL_REVIEW
    runs[1]["coverage"]["target_role"] = "fixed"
    assert _evaluate(policy=policy, runs=runs).kind is RouteKind.MANUAL_REVIEW
    runs.append(_dependency_run(sbom_sha256="f" * 64))
    assert _evaluate(policy=policy, runs=runs).kind is RouteKind.MANUAL_REVIEW
    runs[-1] = _dependency_run()
    assert _evaluate(policy=policy, runs=runs).kind is RouteKind.AUTO_APPROVE
    disabled = RoutingEvaluator().evaluate(
        artifact=_artifact(), policy=policy, runs=runs, findings=[], auto_approve_enabled=False
    )
    assert disabled.kind is RouteKind.MANUAL_REVIEW
    assert disabled.reason_codes == ("auto_approve_disabled",)


def test_clean_complete_runtime_and_dependency_policy_can_auto_approve() -> None:
    policy = _policy(
        auto_approve=True,
        required_stages=["static", "archive_verify", "runtime", "dependency", "egress_observation"],
        dependency_enabled=True,
        egress_enabled=True,
    )
    runs = [
        *_runs(),
        {
            "id": "run-archive",
            "artifact_id": "artifact-routing-v1",
            "type": "archive_verify",
            "status": "succeeded",
            "policy_version_id": POLICY_ID,
            "coverage": {"outcome": "completed", "stage_name": "archive_verify", "complete": True},
        },
        {
            "id": "run-egress",
            "artifact_id": "artifact-routing-v1",
            "type": "egress_observation",
            "status": "succeeded",
            "policy_version_id": POLICY_ID,
            "coverage": {
                "outcome": "completed",
                "stage_name": "egress_observation",
                "complete": True,
            },
        },
    ]
    result = _evaluate(policy=policy, runs=runs)

    assert result.kind is RouteKind.AUTO_APPROVE
    assert result.target_status == ReviewStatus.APPROVED.value
    assert result.reason_codes == ("all_auto_approve_gates_passed",)
    assert result.complete is True
    assert result.version_match is True


def test_paired_runtime_and_dependency_rejects_missing_or_mismatched_sbom() -> None:
    policy = _policy(
        auto_approve=True,
        required_stages=["static", "runtime", "dependency"],
        dependency_enabled=True,
    )
    # Missing paired runtime run -> dependency degraded with dependency_runtime_pair_missing.
    missing_rt = _evaluate(policy=policy, runs=[_runs()[0], _dependency_run()])
    assert missing_rt.kind is RouteKind.MANUAL_REVIEW
    assert "required_stage_missing" in missing_rt.reason_codes
    dep_unit = next(
        unit for unit in missing_rt.coverage["required_units"] if unit["run_type"] == "dependency"
    )
    assert dep_unit["error_code"] == "dependency_runtime_pair_missing"

    # Mismatched SBOM digest -> dependency degraded with dependency_sbom_mismatch.
    mismatched = _evaluate(
        policy=policy,
        runs=[*_runs()[:2], _dependency_run(sbom_sha256="f" * 64)],
    )
    assert mismatched.kind is RouteKind.MANUAL_REVIEW
    assert "required_stage_degraded" in mismatched.reason_codes
    dep_mismatch = next(
        unit for unit in mismatched.coverage["required_units"] if unit["run_type"] == "dependency"
    )
    assert dep_mismatch["error_code"] == "dependency_sbom_mismatch"

    runs = _runs()
    for run in runs[1:]:
        del run["coverage"]["sbom_sha256"]
        del run["dependency_snapshot_sha256"]
    missing = _evaluate(policy=policy, runs=runs)
    assert missing.kind is RouteKind.MANUAL_REVIEW
    assert any(
        unit["error_code"] == "dependency_sbom_missing"
        for unit in missing.coverage["required_units"]
    )


def test_archive_verify_and_egress_observation_deterministic_gates() -> None:
    policy = _policy(
        auto_approve=True,
        degraded_action="fail_closed",
        required_stages=["static", "archive_verify", "runtime", "egress_observation"],
        egress_enabled=True,
    )
    blocked = _evaluate(
        policy=policy,
        runs=[
            *_runs(),
            {
                "id": "run-archive",
                "type": "archive_verify",
                "status": "succeeded",
                "policy_version_id": POLICY_ID,
                "coverage": {
                    "outcome": "blocked",
                    "stage_name": "archive_verify",
                    "complete": True,
                },
            },
            {
                "id": "run-egress",
                "type": "egress_observation",
                "status": "succeeded",
                "policy_version_id": POLICY_ID,
                "coverage": {
                    "outcome": "completed",
                    "stage_name": "egress_observation",
                    "complete": True,
                },
            },
        ],
    )
    assert blocked.kind is RouteKind.AUTO_REJECT
    assert blocked.reason_codes == ("required_stage_blocked",)

    degraded_egress = _evaluate(
        policy=policy,
        runs=[
            *_runs(),
            {
                "id": "run-archive",
                "type": "archive_verify",
                "status": "succeeded",
                "policy_version_id": POLICY_ID,
                "coverage": {
                    "outcome": "completed",
                    "stage_name": "archive_verify",
                    "complete": True,
                },
            },
            {
                "id": "run-egress",
                "type": "egress_observation",
                "status": "failed",
                "policy_version_id": POLICY_ID,
                "coverage": {
                    "outcome": "degraded",
                    "stage_name": "egress_observation",
                    "complete": False,
                },
            },
        ],
    )
    assert degraded_egress.kind is RouteKind.AUTO_REJECT
    assert "policy_fail_closed" in degraded_egress.reason_codes


def test_optional_ocr_skip_authorization_and_rejection() -> None:
    policy = _policy(
        auto_approve=True,
        required_stages=["static", "archive_verify", "runtime", "triage_small_llm"],
        ocr_mode="optional",
        min_skip_confidence=0.95,
    )

    def base_runs(
        *, triage_confidence: float = 0.98, suspicious: bool = False
    ) -> list[dict[str, Any]]:
        return [
            *_runs(),
            {
                "id": "run-archive",
                "type": "archive_verify",
                "status": "succeeded",
                "policy_version_id": POLICY_ID,
                "coverage": {
                    "outcome": "completed",
                    "stage_name": "archive_verify",
                    "complete": True,
                },
            },
            {
                "id": "run-triage",
                "type": "triage_small_llm",
                "status": "succeeded",
                "policy_version_id": POLICY_ID,
                "coverage": {
                    "outcome": "completed",
                    "stage_name": "triage_small_llm",
                    "complete": True,
                    "confidence": triage_confidence,
                    "suspicious": suspicious,
                },
                "raw_result": {"confidence": triage_confidence, "suspicious": suspicious},
            },
            {
                "id": "run-ocr",
                "type": "ocr_deep_review",
                "status": "cancelled",
                "policy_version_id": POLICY_ID,
                "coverage": {
                    "outcome": "skipped",
                    "stage_name": "ocr_deep_review",
                    "complete": False,
                },
            },
        ]

    authorized = _evaluate(policy=policy, runs=base_runs(triage_confidence=0.98, suspicious=False))
    assert authorized.kind is RouteKind.AUTO_APPROVE
    assert authorized.complete is True

    low_conf = _evaluate(policy=policy, runs=base_runs(triage_confidence=0.80, suspicious=False))
    assert low_conf.kind is RouteKind.MANUAL_REVIEW
    assert "ocr_skip_unauthorized" in low_conf.reason_codes

    suspicious = _evaluate(policy=policy, runs=base_runs(triage_confidence=0.99, suspicious=True))
    assert suspicious.kind is RouteKind.MANUAL_REVIEW
    assert "ocr_skip_unauthorized" in suspicious.reason_codes

    with_finding = _evaluate(
        policy=policy,
        runs=base_runs(triage_confidence=0.99, suspicious=False),
        findings=[
            _finding(
                severity="low",
                deterministic=True,
                source="static",
                fingerprint="low-static",
                run_id="run-static",
            )
        ],
    )
    assert with_finding.kind is RouteKind.MANUAL_REVIEW
    assert "ocr_skip_unauthorized" in with_finding.reason_codes


def test_shadow_runtime_and_dependency_runs_are_excluded_from_routing() -> None:
    policy = _policy(auto_approve=True)
    runs = [
        *_runs(),
        {
            "id": "run-shadow",
            "artifact_id": "artifact-routing-v1",
            "type": "runtime",
            "status": "failed",
            "tool_name": "runtime-shadow",
            "policy_version_id": POLICY_ID,
            "coverage": {
                "outcome": "blocked",
                "stage_name": "runtime:shadow",
                "target_role": "shadow",
                "complete": False,
            },
        },
        {
            "id": "run-dep-shadow",
            "artifact_id": "artifact-routing-v1",
            "type": "dependency",
            "status": "failed",
            "tool_name": "runtime-shadow",
            "policy_version_id": POLICY_ID,
            "coverage": {
                "outcome": "failed",
                "stage_name": "dependency:runtime:shadow",
                "target_role": "shadow",
                "complete": False,
            },
        },
    ]
    shadow_finding = _finding(
        severity="critical",
        deterministic=True,
        source="runtime",
        fingerprint="shadow-only-finding",
        run_id="run-shadow",
    )

    result = _evaluate(policy=policy, runs=runs, findings=[shadow_finding])

    assert result.kind is RouteKind.AUTO_APPROVE
    assert "run-shadow" not in result.input_run_ids
    assert "run-dep-shadow" not in result.input_run_ids
    assert result.input_fingerprints == ()


def test_runtime_matrix_uses_exact_run_versions_with_production_coverage_shape() -> None:
    policy_data = _policy(auto_approve=True).model_dump(mode="json")
    policy_data["runtime_targets"].append({"astrbot": "4.27.0", "python": "3.12"})
    runs = _runs()
    runs.append(
        {
            **deepcopy(runs[1]),
            "id": "run-runtime-4-27",
            "astrbot_version": "4.27.0",
        }
    )
    runs.append(_dependency_run(run_id="run-dependency-4-27", astrbot="4.27.0"))

    policy = ReviewPolicyV1.model_validate(policy_data)
    without_second_pair = _evaluate(policy=policy, runs=runs[:-1])
    assert without_second_pair.kind is RouteKind.MANUAL_REVIEW
    complete = _evaluate(policy=policy, runs=runs)
    missing_target = _evaluate(policy=policy, runs=runs[:3])

    assert complete.kind is RouteKind.AUTO_APPROVE
    assert complete.input_run_ids == (
        "run-dependency",
        "run-dependency-4-27",
        "run-runtime",
        "run-runtime-4-27",
        "run-static",
    )
    assert missing_target.kind is RouteKind.MANUAL_REVIEW
    assert "runtime:4.27.0:python-3.12" in missing_target.coverage["missing_units"]


def test_only_deterministic_critical_can_auto_reject_and_model_failure_is_advisory() -> None:
    deterministic = _evaluate(
        findings=[
            _finding(
                severity="critical",
                deterministic=True,
                source="runtime",
                run_id="run-runtime",
            )
        ]
    )
    policy = _policy(
        auto_approve=True,
        degraded_action="fail_closed",
        required_stages=[
            "static",
            "archive_verify",
            "runtime",
            "triage_small_llm",
            "ocr_deep_review",
        ],
        ocr_mode="required",
    )
    advisory_runs = [
        *_runs(),
        {
            "id": "run-archive",
            "type": "archive_verify",
            "status": "succeeded",
            "policy_version_id": POLICY_ID,
            "coverage": {"outcome": "completed", "stage_name": "archive_verify", "complete": True},
        },
        {
            "id": "run-triage",
            "type": "triage_small_llm",
            "status": "succeeded",
            "policy_version_id": POLICY_ID,
            "coverage": {
                "outcome": "completed",
                "stage_name": "triage_small_llm",
                "complete": True,
            },
        },
        {
            "id": "run-ocr",
            "type": "ocr_deep_review",
            "status": "failed",
            "policy_version_id": POLICY_ID,
            "coverage": {"outcome": "degraded", "stage_name": "ocr_deep_review", "complete": False},
        },
    ]
    advisory_only = _evaluate(
        policy=policy,
        runs=advisory_runs,
        findings=[
            _finding(
                severity="critical",
                deterministic=False,
                source="llm",
                run_id="run-triage",
            )
        ],
    )
    deterministic_with_degraded_model = _evaluate(
        policy=policy,
        runs=advisory_runs,
        findings=[
            _finding(
                severity="critical",
                deterministic=True,
                source="static",
                run_id="run-static",
            )
        ],
    )

    assert deterministic.kind is RouteKind.AUTO_REJECT
    assert deterministic.target_status == ReviewStatus.REJECTED.value
    assert deterministic.input_fingerprints == ("finding-risk",)
    assert advisory_only.kind is RouteKind.MANUAL_REVIEW
    assert "advisory_stage_degraded" in advisory_only.reason_codes
    assert "finding_requires_manual_review" in advisory_only.reason_codes
    assert deterministic_with_degraded_model.kind is RouteKind.AUTO_REJECT


@pytest.mark.parametrize(
    ("mutation", "expected_reason"),
    [
        ("degraded", "required_stage_degraded"),
        ("incomplete", "required_stage_incomplete"),
        ("missing", "required_stage_missing"),
        ("version", "artifact_review_version_mismatch"),
    ],
)
def test_incomplete_or_drifted_inputs_never_auto_approve(
    mutation: str,
    expected_reason: str,
) -> None:
    runs = deepcopy(_runs())
    artifact = _artifact()
    if mutation == "degraded":
        runs[1]["status"] = "failed"
        runs[1]["coverage"] = {
            "outcome": "degraded",
            "stage_name": "runtime",
            "complete": False,
        }
    elif mutation == "incomplete":
        runs[1]["coverage"]["complete"] = False
    elif mutation == "missing":
        runs = runs[:1]
    else:
        artifact["normalized_version"] = "1.1.0"

    result = _evaluate(
        policy=_policy(auto_approve=True),
        artifact=artifact,
        runs=runs,
    )

    assert result.kind is RouteKind.MANUAL_REVIEW
    assert expected_reason in result.reason_codes


def test_completed_import_graph_with_incomplete_coverage_does_not_block_without_legacy_llm() -> (
    None
):
    policy_data = _policy(auto_approve=True).model_dump(mode="json")
    policy_data["required_stages"] = ["static", "diff", "import_graph", "runtime"]
    runs = [
        *_runs(),
        {
            "id": "run-diff",
            "artifact_id": "artifact-routing-v1",
            "type": "diff",
            "status": "succeeded",
            "tool_name": "artifact-diff",
            "tool_version": "artifact-diff-v1",
            "policy_version_id": POLICY_ID,
            "coverage": {
                "outcome": "completed",
                "stage_name": "diff",
                "complete": False,
                "reason": "diff_base_missing",
            },
        },
        {
            "id": "run-import-graph",
            "artifact_id": "artifact-routing-v1",
            "type": "import_graph",
            "status": "succeeded",
            "tool_name": "python-ast-import-graph",
            "tool_version": "python-ast-import-graph-v1",
            "policy_version_id": POLICY_ID,
            "coverage": {
                "outcome": "completed",
                "stage_name": "import_graph",
                "complete": False,
                "full_review_required": True,
                "reasons": ["dynamic_import:main.py:1"],
            },
        },
    ]

    without_llm = _evaluate(
        policy=ReviewPolicyV1.model_validate(policy_data),
        runs=runs,
    )
    assert without_llm.kind is RouteKind.AUTO_APPROVE
    assert without_llm.reason_codes == ("all_auto_approve_gates_passed",)

    degraded_runs = deepcopy(runs)
    diff = next(run for run in degraded_runs if run["type"] == "diff")
    diff["status"] = "failed"
    diff["coverage"]["outcome"] = "degraded"
    degraded_without_llm = _evaluate(
        policy=ReviewPolicyV1.model_validate(policy_data),
        runs=degraded_runs,
    )
    assert degraded_without_llm.kind is RouteKind.MANUAL_REVIEW
    assert "required_stage_degraded" in degraded_without_llm.reason_codes


def test_fail_closed_policy_rejects_production_runtime_failure() -> None:
    runs = deepcopy(_runs())
    runs[1]["status"] = "failed"
    runs[1]["coverage"] = {
        "outcome": "failed",
        "stage_name": "runtime",
        "complete": False,
    }

    result = _evaluate(
        policy=_policy(degraded_action="fail_closed"),
        runs=runs,
    )

    assert result.kind is RouteKind.AUTO_REJECT
    assert "policy_fail_closed" in result.reason_codes


def test_finding_threshold_and_policy_snapshot_filter_are_explicit() -> None:
    below_threshold = _evaluate(
        policy=_policy(auto_approve=True),
        findings=[_finding(severity="low", deterministic=True, source="static", fingerprint="low")],
    )
    cross_policy_runs = _runs()
    cross_policy_runs.append(
        {
            "id": "run-old-policy",
            "artifact_id": "artifact-routing-v1",
            "type": "static",
            "status": "succeeded",
            "policy_version_id": "policy-old",
            "coverage": {"outcome": "completed", "stage_name": "static"},
        }
    )
    cross_policy = _evaluate(
        policy=_policy(auto_approve=True),
        runs=cross_policy_runs,
        findings=[
            {
                **_finding(
                    severity="critical",
                    deterministic=True,
                    source="static",
                    fingerprint="old-critical",
                ),
                "run_id": "run-old-policy",
            }
        ],
    )

    assert below_threshold.kind is RouteKind.AUTO_APPROVE
    assert cross_policy.kind is RouteKind.AUTO_APPROVE
    assert cross_policy.input_fingerprints == ()


def test_py006_advisory_cannot_auto_approve_even_under_strict_policy() -> None:
    advisory_hint = _finding(
        severity="medium",
        deterministic=False,
        source="static",
        fingerprint="py006-unconfirmed",
        run_id="run-static",
    )
    for active in (_policy(auto_approve=True), _policy(auto_approve=True, reject_at="high")):
        isolated = _evaluate(policy=active, findings=[advisory_hint])
        assert isolated.kind is RouteKind.MANUAL_REVIEW
        assert isolated.reason_codes == ("finding_requires_manual_review",)

    confirmed = _finding(
        severity="critical",
        deterministic=True,
        source="static",
        fingerprint="py006-confirmed",
        run_id="run-static",
    )
    assert (
        _evaluate(policy=_policy(auto_approve=True), findings=[confirmed]).kind
        is RouteKind.AUTO_REJECT
    )


async def _repository_fixture(
    *,
    auto_approve: bool = True,
    retired_stage: bool = False,
) -> tuple[
    InMemoryArtifactRepository,
    dict[str, Any],
    dict[str, Any],
    RoutingEvaluation,
]:
    store = InMemoryMarketStore()
    owner = store.upsert_github_user({"id": "owner-1", "login": "alice", "name": "Alice"})
    plugin = store.register_plugin(
        owner,
        {
            "name": "astrbot_plugin_demo",
            "display_name": "Demo",
            "desc": "Demo plugin",
            "author": "Alice",
            "repo": "https://github.com/alice/astrbot_plugin_demo",
            "category": "other",
        },
    )
    store.update_plugin_metadata(plugin["id"], {"repo_version": "v1.0.0"})
    repository = InMemoryArtifactRepository(store)
    if retired_stage:
        policy_dict = _policy(auto_approve=auto_approve).model_dump(mode="json")
        policy_dict["required_stages"].append("clamav")
        policy_dict["malware"] = {"clamav": True}
        policy_model = ReviewPolicyV1.model_validate(policy_dict)
    else:
        policy_model = _policy(auto_approve=auto_approve)
    policy = await repository.create_review_policy(
        {
            "version": "routing-policy-v1",
            "schema_version": "1",
            "status": "active",
            "is_default": True,
            "policy": policy_model.model_dump(mode="json"),
            "policy_sha256": review_policy_sha256(policy_model),
            "validation_summary": {"valid": True},
            "validated_at": datetime.now(UTC).isoformat(),
            "activated_at": datetime.now(UTC).isoformat(),
        }
    )
    artifact = await repository.create_artifact(
        {
            "plugin_id": plugin["id"],
            "version": "v1.0.0",
            "normalized_version": "1.0.0",
            "source_type": "upload",
            "source_repo": plugin["repo"],
            "archive_sha256": "a" * 64,
            "tree_sha256": "b" * 64,
            "size_bytes": 128,
            "quarantine_key": "artifacts/routing/source.zip",
            "submitted_by": owner["id"],
            "policy_version_id": policy["id"],
        }
    )
    await repository.transition_review_status(artifact["id"], "prechecking")
    artifact = await repository.transition_review_status(artifact["id"], "scanning")
    assert artifact is not None
    runs: list[dict[str, Any]] = []
    for value in _runs():
        current = {
            **value,
            "artifact_id": artifact["id"],
            "policy_version_id": policy["id"],
        }
        runs.append(await repository.create_review_run(current))
    if retired_stage:
        runs.append(
            await repository.create_review_run(
                {
                    "id": "run-clamav",
                    "artifact_id": artifact["id"],
                    "type": "clamav",
                    "status": "succeeded",
                    "policy_version_id": policy["id"],
                    "coverage": {"outcome": "completed", "stage_name": "clamav", "complete": True},
                }
            )
        )
    current_artifact = await repository.get_artifact(artifact["id"])
    if current_artifact is None:
        raise AssertionError("artifact disappeared while building the routing fixture")
    evaluation = RoutingEvaluator().evaluate(
        artifact=current_artifact,
        policy=policy_model,
        runs=await repository.list_review_runs(artifact["id"]),
        findings=[],
    )
    assert evaluation.kind is (RouteKind.AUTO_APPROVE if auto_approve else RouteKind.MANUAL_REVIEW)
    return repository, current_artifact, policy, evaluation


def _stage_context(
    repository: InMemoryArtifactRepository,
    storage: LocalArtifactStorage,
    artifact: dict[str, Any],
    policy: dict[str, Any],
    *,
    attempts: int = 1,
) -> StageContext:
    return StageContext.create(
        job={
            "id": "job-routing-v1",
            "artifact_id": artifact["id"],
            "type": "route_review",
            "attempts": attempts,
            "policy_version_id": policy["id"],
            "payload": {
                "stage": "routing",
                "tool_version": "routing-v1",
                "stage_states": {"static": "completed", "runtime": "completed"},
            },
        },
        artifact=artifact,
        policy=policy,
        repository=repository,
        storage=storage,
        tools={},
        logger=logging.getLogger("test-routing"),
    )


def test_routing_stage_defers_while_active_external_request_exists(tmp_path: Path) -> None:
    async def scenario() -> tuple[Any, dict[str, Any]]:
        repository, artifact, policy, _ = await _repository_fixture(auto_approve=True)
        await repository.create_external_review_request(
            {
                "request_id": "xrv_active_defer",
                "artifact_id": artifact["id"],
                "attempt": 1,
                "reviewer_id": "reviewer-lab-1",
                "policy_version_id": policy["id"],
                "source_snapshot": {"archive_sha256": artifact["archive_sha256"]},
                "target_snapshot": {},
                "request_body": b"{}",
                "request_sha256": "c" * 64,
                "queue_deadline_at": datetime.now(UTC) + timedelta(minutes=30),
                "deadline_at": datetime.now(UTC) + timedelta(minutes=35),
            }
        )
        outcome = await RoutingStage().execute(
            _stage_context(
                repository,
                LocalArtifactStorage(tmp_path, "https://cdn.example.test"),
                artifact,
                policy,
            )
        )
        current = await repository.get_artifact(artifact["id"])
        assert current is not None
        return outcome, current

    outcome, artifact = asyncio.run(scenario())

    assert outcome.kind is StageOutcomeKind.COMPLETED
    assert outcome.coverage["deferred"] is True
    assert outcome.coverage["active_request_id"] == "xrv_active_defer"
    assert artifact["review_status"] == "scanning"


def test_routing_stage_blocks_auto_approve_for_retired_policy_snapshot(tmp_path: Path) -> None:
    async def scenario() -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
        repository, artifact, policy, _ = await _repository_fixture(
            auto_approve=True, retired_stage=True
        )
        outcome = await RoutingStage(auto_approve_enabled=True).execute(
            _stage_context(
                repository,
                LocalArtifactStorage(tmp_path, "https://cdn.example.test"),
                artifact,
                policy,
            )
        )
        current = await repository.get_artifact(artifact["id"])
        assert current is not None
        return outcome, current, await repository.list_review_decisions(artifact["id"])

    outcome, artifact, decisions = asyncio.run(scenario())

    assert outcome.kind is StageOutcomeKind.COMPLETED
    assert outcome.coverage["route"] == "manual_review"
    assert "artifact_policy_incompatible" in outcome.coverage["reason_codes"]
    assert artifact["review_status"] == "pending_review"
    assert decisions == []


def test_atomic_auto_approve_is_idempotent_and_enqueues_existing_publish_job() -> None:
    async def scenario() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        repository, artifact, policy, evaluation = await _repository_fixture()
        repository.store.update_plugin_metadata(artifact["plugin_id"], {"repo_version": "v2.0.0"})
        results = await asyncio.gather(
            *(
                repository.auto_approve_artifact(
                    artifact["id"],
                    reason=evaluation.summary,
                    expected_archive_sha256=artifact["archive_sha256"],
                    expected_version="v1.0.0",
                    idempotency_key="routing-auto-approve-once",
                    policy_version_id=policy["id"],
                    input_run_ids=evaluation.input_run_ids,
                    input_fingerprints=evaluation.input_fingerprints,
                    coverage_sha256=evaluation.coverage_sha256,
                    metadata={"routing": dict(evaluation.coverage)},
                    risk_level=evaluation.risk_level,
                )
                for _ in range(12)
            )
        )
        return (
            [item for item in results if item is not None],
            await repository.list_review_decisions(artifact["id"]),
            await repository.list_artifact_jobs(artifact["id"]),
        )

    results, decisions, jobs = asyncio.run(scenario())

    assert len(results) == 12
    assert {item["review_status"] for item in results} == {"approved"}
    assert [item["action"] for item in decisions] == ["auto_approve"]
    assert decisions[0]["source"] == "policy"
    assert decisions[0]["input_run_ids"] == ["run-dependency", "run-runtime", "run-static"]
    assert len(decisions[0]["coverage_sha256"]) == 64
    assert [item["type"] for item in jobs] == ["publish"]
    assert jobs[0]["idempotency_key"].startswith("publish:")
    assert jobs[0]["payload"] == {
        "expected_repo_version": "v1.0.0",
        "archive_sha256": "a" * 64,
        "tree_sha256": "b" * 64,
    }


def test_atomic_auto_approve_rejects_hash_drift_without_partial_state() -> None:
    async def scenario() -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        repository, artifact, policy, evaluation = await _repository_fixture()
        with pytest.raises(ValueError, match="artifact_identity_changed"):
            await repository.auto_approve_artifact(
                artifact["id"],
                reason=evaluation.summary,
                expected_archive_sha256="c" * 64,
                expected_version="v1.0.0",
                idempotency_key="routing-auto-approve-drift",
                policy_version_id=policy["id"],
                input_run_ids=evaluation.input_run_ids,
                input_fingerprints=evaluation.input_fingerprints,
                coverage_sha256=evaluation.coverage_sha256,
                metadata={"routing": dict(evaluation.coverage)},
                risk_level=evaluation.risk_level,
            )
        current = await repository.get_artifact(artifact["id"])
        assert current is not None
        return (
            current,
            await repository.list_review_decisions(artifact["id"]),
            await repository.list_artifact_jobs(artifact["id"]),
        )

    artifact, decisions, jobs = asyncio.run(scenario())

    assert artifact["review_status"] == "scanning"
    assert decisions == []
    assert jobs == []


def test_concurrent_auto_approve_and_admin_reject_have_one_legal_winner() -> None:
    async def scenario() -> tuple[
        tuple[
            dict[str, Any] | BaseException | None,
            dict[str, Any] | BaseException | None,
        ],
        dict[str, Any],
        list[dict[str, Any]],
    ]:
        repository, artifact, policy, evaluation = await _repository_fixture()
        results = await asyncio.gather(
            repository.auto_approve_artifact(
                artifact["id"],
                reason=evaluation.summary,
                expected_archive_sha256=artifact["archive_sha256"],
                expected_version="v1.0.0",
                idempotency_key="routing-auto-approve-race",
                policy_version_id=policy["id"],
                input_run_ids=evaluation.input_run_ids,
                input_fingerprints=evaluation.input_fingerprints,
                coverage_sha256=evaluation.coverage_sha256,
                metadata={"routing": dict(evaluation.coverage)},
                risk_level=evaluation.risk_level,
            ),
            repository.decide_artifact(
                artifact["id"],
                action="reject",
                target_status="rejected",
                reason="Administrator rejected concurrently",
                reviewer={"id": "admin-1", "internal_username": "admin"},
                idempotency_key="admin-reject-race",
                policy_version_id=policy["id"],
            ),
            return_exceptions=True,
        )
        current = await repository.get_artifact(artifact["id"])
        assert current is not None
        return results, current, await repository.list_review_decisions(artifact["id"])

    results, artifact, decisions = asyncio.run(scenario())

    assert artifact["review_status"] in {"approved", "rejected"}
    assert len(decisions) == 1
    assert sum(isinstance(item, ArtifactStateError) for item in results) == 1


def test_routing_stage_manual_path_records_run_without_automatic_decision(
    tmp_path: Path,
) -> None:
    async def scenario() -> tuple[Any, dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        repository, artifact, policy, _ = await _repository_fixture(auto_approve=False)
        outcome = await RoutingStage().execute(
            _stage_context(
                repository,
                LocalArtifactStorage(tmp_path, "https://cdn.example.test"),
                artifact,
                policy,
            )
        )
        current = await repository.get_artifact(artifact["id"])
        assert current is not None
        return (
            outcome,
            current,
            await repository.list_review_runs(artifact["id"]),
            await repository.list_review_decisions(artifact["id"]),
        )

    outcome, artifact, runs, decisions = asyncio.run(scenario())

    assert outcome.kind is StageOutcomeKind.COMPLETED
    assert artifact["review_status"] == "pending_review"
    assert decisions == []
    routing = next(item for item in runs if item["type"] == "routing")
    assert routing["status"] == "succeeded"
    assert routing["coverage"]["route"] == "manual_review"
    assert routing["coverage"]["reason_codes"] == ["auto_approve_disabled"]


def test_routing_stage_auto_rejects_deterministic_critical_with_audit_inputs(
    tmp_path: Path,
) -> None:
    async def scenario() -> tuple[Any, dict[str, Any], dict[str, Any], dict[str, Any]]:
        repository, artifact, policy, _ = await _repository_fixture(auto_approve=True)
        static_run = next(
            item
            for item in await repository.list_review_runs(artifact["id"])
            if item["type"] == "static"
        )
        await repository.replace_findings(
            artifact["id"],
            static_run["id"],
            [
                {
                    "fingerprint": "deterministic-critical-route",
                    "severity": "critical",
                    "category": "code_execution",
                    "message": "Confirmed deterministic critical risk",
                    "source": "runtime",
                    "deterministic": True,
                }
            ],
        )
        outcome = await RoutingStage().execute(
            _stage_context(
                repository,
                LocalArtifactStorage(tmp_path, "https://cdn.example.test"),
                artifact,
                policy,
            )
        )
        current = await repository.get_artifact(artifact["id"])
        decisions = await repository.list_review_decisions(artifact["id"])
        assert current is not None
        alert = next(
            item for item in repository.outbox.values() if item["event_type"] == "artifact_rejected"
        )
        return outcome, current, decisions[0], alert

    outcome, artifact, decision, alert = asyncio.run(scenario())

    assert outcome.kind is StageOutcomeKind.COMPLETED
    assert artifact["review_status"] == "rejected"
    assert artifact["risk_level"] == "critical"
    assert decision["action"] == "auto_reject"
    assert decision["source"] == "policy"
    assert decision["input_fingerprints"] == ["deterministic-critical-route"]
    assert decision["input_run_ids"] == ["run-dependency", "run-runtime", "run-static"]
    assert decision["metadata"]["routing"]["route"] == "auto_reject"
    assert alert["payload"]["critical"] is True
    assert alert["payload"]["risk_level"] == "critical"


def test_routing_stage_auto_approve_is_recoverable_after_job_ack_loss(tmp_path: Path) -> None:
    async def scenario() -> tuple[Any, Any, dict[str, Any], list[Any], list[Any], list[Any]]:
        repository, artifact, policy, _ = await _repository_fixture(auto_approve=True)
        storage = LocalArtifactStorage(tmp_path, "https://cdn.example.test")
        first = await RoutingStage(auto_approve_enabled=True).execute(
            _stage_context(repository, storage, artifact, policy)
        )
        current = await repository.get_artifact(artifact["id"])
        assert current is not None
        recovered = await RoutingStage().execute(
            _stage_context(repository, storage, current, policy, attempts=2)
        )
        return (
            first,
            recovered,
            current,
            await repository.list_review_runs(artifact["id"]),
            await repository.list_review_decisions(artifact["id"]),
            await repository.list_artifact_jobs(artifact["id"]),
        )

    first, recovered, artifact, runs, decisions, jobs = asyncio.run(scenario())

    assert first.kind is StageOutcomeKind.COMPLETED
    assert artifact["review_status"] == "approved"
    assert recovered.kind is StageOutcomeKind.COMPLETED
    assert recovered.coverage["recovered"] is True
    assert sum(item["type"] == "routing" and item["status"] == "succeeded" for item in runs) == 1
    assert [item["action"] for item in decisions] == ["auto_approve"]
    assert [item["type"] for item in jobs] == ["publish"]


def test_routing_stage_recovers_crash_after_decision_before_run_completion(tmp_path: Path) -> None:
    async def scenario() -> tuple[Any, dict[str, Any], list[Any], list[Any], list[Any]]:
        repository, artifact, policy, evaluation = await _repository_fixture(auto_approve=True)
        await repository.create_review_run(
            {
                "artifact_id": artifact["id"],
                "type": "routing",
                "status": "running",
                "attempt": 1,
                "tool_name": "routing",
                "tool_version": "routing-v1",
                "policy_version_id": policy["id"],
                "input_sha256": evaluation.coverage_sha256,
                "idempotency_key": "routing-run:job-routing-v1:attempt-1",
                "coverage": {"stage_name": "routing"},
            }
        )
        decision_key = (
            f"routing:{artifact['id']}:{policy['id']}:auto_approve:{evaluation.coverage_sha256}"
        )
        await repository.auto_approve_artifact(
            artifact["id"],
            reason=evaluation.summary,
            expected_archive_sha256=artifact["archive_sha256"],
            expected_version="v1.0.0",
            idempotency_key=decision_key,
            policy_version_id=policy["id"],
            input_run_ids=evaluation.input_run_ids,
            input_fingerprints=evaluation.input_fingerprints,
            coverage_sha256=evaluation.coverage_sha256,
            metadata={"routing": dict(evaluation.coverage)},
            risk_level=evaluation.risk_level,
        )
        current = await repository.get_artifact(artifact["id"])
        assert current is not None
        recovered = await RoutingStage().execute(
            _stage_context(
                repository,
                LocalArtifactStorage(tmp_path, "https://cdn.example.test"),
                current,
                policy,
                attempts=2,
            )
        )
        refreshed = await repository.get_artifact(artifact["id"])
        assert refreshed is not None
        return (
            recovered,
            refreshed,
            await repository.list_review_runs(artifact["id"]),
            await repository.list_review_decisions(artifact["id"]),
            await repository.list_artifact_jobs(artifact["id"]),
        )

    recovered, artifact, runs, decisions, jobs = asyncio.run(scenario())

    assert recovered.kind is StageOutcomeKind.COMPLETED
    assert recovered.coverage["recovered"] is True
    assert artifact["automated_review_completed_at"] is not None
    routing_runs = [item for item in runs if item["type"] == "routing"]
    assert len(routing_runs) == 1
    assert routing_runs[0]["status"] == "succeeded"
    assert [item["action"] for item in decisions] == ["auto_approve"]
    assert [item["type"] for item in jobs] == ["publish"]


def test_routing_stage_does_not_recover_an_admin_decision_as_policy(tmp_path: Path) -> None:
    async def scenario() -> tuple[Any, list[Any], list[Any], list[Any]]:
        repository, artifact, policy, evaluation = await _repository_fixture(auto_approve=True)
        await repository.create_review_run(
            {
                "artifact_id": artifact["id"],
                "type": "routing",
                "status": "running",
                "attempt": 1,
                "tool_name": "routing",
                "tool_version": "routing-v1",
                "policy_version_id": policy["id"],
                "input_sha256": evaluation.coverage_sha256,
                "idempotency_key": "routing-run:job-routing-v1:attempt-1",
                "coverage": {"stage_name": "routing"},
            }
        )
        await repository.decide_artifact(
            artifact["id"],
            action="reject",
            target_status="rejected",
            reason="Administrator won the concurrent decision",
            reviewer={"id": "admin-1", "internal_username": "admin"},
            idempotency_key="admin-won-routing-race",
            policy_version_id=policy["id"],
        )
        current = await repository.get_artifact(artifact["id"])
        assert current is not None
        outcome = await RoutingStage().execute(
            _stage_context(
                repository,
                LocalArtifactStorage(tmp_path, "https://cdn.example.test"),
                current,
                policy,
                attempts=2,
            )
        )
        return (
            outcome,
            await repository.list_review_runs(artifact["id"]),
            await repository.list_review_decisions(artifact["id"]),
            await repository.list_artifact_jobs(artifact["id"]),
        )

    outcome, runs, decisions, jobs = asyncio.run(scenario())

    assert outcome.kind is StageOutcomeKind.TERMINAL_FAILURE
    assert outcome.error_code == "artifact_route_conflict"
    routing_runs = [item for item in runs if item["type"] == "routing"]
    assert len(routing_runs) == 1
    assert routing_runs[0]["status"] == "failed"
    assert routing_runs[0]["coverage"]["observed_status"] == "rejected"
    assert [item["action"] for item in decisions] == ["reject"]
    assert jobs == []


@pytest.mark.parametrize(
    "terminal_fields",
    [
        {"terminal_status": "failed", "terminal_reason": "failed", "phase": "failed"},
        {"terminal_status": "queue_timeout", "terminal_reason": "queue_timeout", "phase": "failed"},
        {
            "terminal_status": "execution_timeout",
            "terminal_reason": "execution_timeout",
            "phase": "failed",
        },
        {
            "terminal_status": "external_review_timeout",
            "terminal_reason": "external_review_timeout",
            "phase": "failed",
        },
        {"terminal_status": "failed", "terminal_reason": "upstream_timeout", "phase": "failed"},
    ],
)
def test_routing_stage_blocks_auto_approve_on_failed_terminal_external_request(
    tmp_path: Path, terminal_fields: dict[str, str]
) -> None:
    async def scenario() -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
        repository, artifact, policy, _ = await _repository_fixture(auto_approve=True)
        row = await repository.create_external_review_request(
            {
                "request_id": "xrv_terminal_failed",
                "artifact_id": artifact["id"],
                "attempt": 1,
                "reviewer_id": "reviewer-lab-1",
                "policy_version_id": policy["id"],
                "source_snapshot": {"archive_sha256": artifact["archive_sha256"]},
                "target_snapshot": {},
                "request_body": b"{}",
                "request_sha256": "d" * 64,
                "queue_deadline_at": datetime.now(UTC) + timedelta(minutes=30),
                "deadline_at": datetime.now(UTC) + timedelta(minutes=35),
            }
        )
        stored = repository.external_review_requests[row["request_id"]]
        stored.update(
            {
                **terminal_fields,
                "request_state": "terminal",
                "finished_at": datetime.now(UTC).isoformat(),
            }
        )
        outcome = await RoutingStage(auto_approve_enabled=True).execute(
            _stage_context(
                repository,
                LocalArtifactStorage(tmp_path, "https://cdn.example.test"),
                artifact,
                policy,
            )
        )
        current = await repository.get_artifact(artifact["id"])
        assert current is not None
        decisions = await repository.list_review_decisions(artifact["id"])
        return outcome, current, decisions

    outcome, artifact, decisions = asyncio.run(scenario())
    assert outcome.kind is StageOutcomeKind.COMPLETED
    assert artifact["review_status"] == "pending_review"
    assert not any(item["action"] == "auto_approve" for item in decisions)


def test_routing_stage_keeps_deterministic_reject_and_allows_newer_completed_retry(
    tmp_path: Path,
) -> None:
    async def reject_case() -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
        repository, artifact, policy, _ = await _repository_fixture(auto_approve=True)
        # 注入一条独立确认的 critical 确定性发现，同时外部审查终态失败。
        runs = await repository.list_review_runs(artifact["id"])
        static_run = next(r for r in runs if r["type"] == "static")
        await repository.replace_findings(
            artifact["id"],
            static_run["id"],
            [
                {
                    "fingerprint": "fp-independent-critical",
                    "severity": "critical",
                    "category": "code_execution",
                    "message": "Confirmed independent deterministic critical",
                    "source": "runtime",
                    "deterministic": True,
                }
            ],
        )
        row = await repository.create_external_review_request(
            {
                "request_id": "xrv_terminal_with_block",
                "artifact_id": artifact["id"],
                "attempt": 1,
                "reviewer_id": "reviewer-lab-1",
                "policy_version_id": policy["id"],
                "source_snapshot": {"archive_sha256": artifact["archive_sha256"]},
                "target_snapshot": {},
                "request_body": b"{}",
                "request_sha256": "e" * 64,
                "queue_deadline_at": datetime.now(UTC) + timedelta(minutes=30),
                "deadline_at": datetime.now(UTC) + timedelta(minutes=35),
            }
        )
        repository.external_review_requests[row["request_id"]].update(
            {
                "terminal_status": "failed",
                "terminal_reason": "execution_timeout",
                "phase": "failed",
                "request_state": "terminal",
                "finished_at": datetime.now(UTC).isoformat(),
            }
        )
        outcome = await RoutingStage(auto_approve_enabled=True).execute(
            _stage_context(
                repository,
                LocalArtifactStorage(tmp_path, "https://cdn.example.test"),
                artifact,
                policy,
            )
        )
        current = await repository.get_artifact(artifact["id"])
        assert current is not None
        decisions = await repository.list_review_decisions(artifact["id"])
        return outcome, current, decisions

    outcome, artifact, decisions = asyncio.run(reject_case())
    assert outcome.kind is StageOutcomeKind.COMPLETED
    assert artifact["review_status"] == "rejected"
    assert any(item["action"] == "auto_reject" for item in decisions)

    async def retry_success_case() -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
        repository, artifact, policy, _ = await _repository_fixture(auto_approve=True)
        for req_id, attempt, terminal_status, reason, finished in (
            (
                "xrv_attempt_1_failed",
                1,
                "failed",
                "queue_timeout",
                (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
            ),
            (
                "xrv_attempt_2_ok",
                2,
                "completed",
                "",
                datetime.now(UTC).isoformat(),
            ),
        ):
            row = await repository.create_external_review_request(
                {
                    "request_id": req_id,
                    "artifact_id": artifact["id"],
                    "attempt": attempt,
                    "reviewer_id": "reviewer-lab-1",
                    "policy_version_id": policy["id"],
                    "source_snapshot": {"archive_sha256": artifact["archive_sha256"]},
                    "target_snapshot": {},
                    "request_body": b"{}",
                    "request_sha256": "f" * 64,
                    "queue_deadline_at": datetime.now(UTC) + timedelta(minutes=30),
                    "deadline_at": datetime.now(UTC) + timedelta(minutes=35),
                }
            )
            repository.external_review_requests[row["request_id"]].update(
                {
                    "terminal_status": terminal_status,
                    "terminal_reason": reason,
                    "phase": "completed" if terminal_status == "completed" else "failed",
                    "request_state": "terminal",
                    "finished_at": finished,
                }
            )
        outcome = await RoutingStage(auto_approve_enabled=True).execute(
            _stage_context(
                repository,
                LocalArtifactStorage(tmp_path, "https://cdn.example.test"),
                artifact,
                policy,
            )
        )
        current = await repository.get_artifact(artifact["id"])
        assert current is not None
        decisions = await repository.list_review_decisions(artifact["id"])
        return outcome, current, decisions

    outcome_ok, artifact_ok, decisions_ok = asyncio.run(retry_success_case())
    assert outcome_ok.kind is StageOutcomeKind.COMPLETED
    assert artifact_ok["review_status"] == "approved"
    assert any(item["action"] == "auto_approve" for item in decisions_ok)


def test_routing_stage_recovers_external_terminal_manual_review_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> tuple[Any, dict[str, Any], list[dict[str, Any]], str, list[Any]]:
        repository, artifact, policy, base_eval = await _repository_fixture(auto_approve=True)
        assert base_eval.kind is RouteKind.AUTO_APPROVE
        row = await repository.create_external_review_request(
            {
                "request_id": "xrv_crash_terminal_guard",
                "artifact_id": artifact["id"],
                "attempt": 1,
                "reviewer_id": "reviewer-lab-1",
                "policy_version_id": policy["id"],
                "source_snapshot": {"archive_sha256": artifact["archive_sha256"]},
                "target_snapshot": {},
                "request_body": b"{}",
                "request_sha256": "c" * 64,
                "queue_deadline_at": datetime.now(UTC) + timedelta(minutes=30),
                "deadline_at": datetime.now(UTC) + timedelta(minutes=35),
            }
        )
        repository.external_review_requests[row["request_id"]].update(
            {
                "terminal_status": "failed",
                "terminal_reason": "execution_timeout",
                "phase": "failed",
                "request_state": "terminal",
                "finished_at": datetime.now(UTC).isoformat(),
            }
        )
        storage = LocalArtifactStorage(tmp_path, "https://cdn.example.test")
        real_complete = repository.complete_review_run
        crashed = False

        async def crash_before_run_completion(run_id: str, payload: dict[str, Any]) -> Any:
            nonlocal crashed
            if not crashed and payload.get("status") == "succeeded":
                crashed = True
                raise RuntimeError("simulated crash after manual review transition")
            return await real_complete(run_id, payload)

        monkeypatch.setattr(repository, "complete_review_run", crash_before_run_completion)
        with pytest.raises(RuntimeError, match="simulated crash"):
            await RoutingStage(auto_approve_enabled=True).execute(
                _stage_context(repository, storage, artifact, policy)
            )

        mid_artifact = await repository.get_artifact(artifact["id"])
        assert mid_artifact is not None
        assert mid_artifact["review_status"] == "pending_review"
        mid_routing = [
            r for r in await repository.list_review_runs(artifact["id"]) if r["type"] == "routing"
        ]
        assert len(mid_routing) == 1
        assert mid_routing[0]["status"] == "running"
        saved_input_sha = str(mid_routing[0]["input_sha256"])
        assert saved_input_sha != base_eval.coverage_sha256

        monkeypatch.setattr(repository, "complete_review_run", real_complete)
        recovered = await RoutingStage(auto_approve_enabled=True).execute(
            _stage_context(repository, storage, mid_artifact, policy, attempts=2)
        )
        refreshed = await repository.get_artifact(artifact["id"])
        assert refreshed is not None
        routing_runs = [
            r for r in await repository.list_review_runs(artifact["id"]) if r["type"] == "routing"
        ]
        events = [
            item
            for item in repository.outbox.values()
            if item["event_type"] == "artifact_pending_review"
        ]
        return recovered, refreshed, routing_runs, saved_input_sha, events

    recovered, artifact, routing_runs, saved_input_sha, events = asyncio.run(scenario())
    assert recovered.kind is StageOutcomeKind.COMPLETED
    assert recovered.coverage["recovered"] is True
    assert recovered.coverage["route"] == "manual_review"
    assert recovered.coverage["coverage_sha256"] == saved_input_sha
    assert artifact["review_status"] == "pending_review"
    assert artifact["automated_review_completed_at"] is not None
    assert len(routing_runs) == 1
    run = routing_runs[0]
    assert run["status"] == "succeeded"
    assert run["input_sha256"] == saved_input_sha
    assert run["output_sha256"] == saved_input_sha
    assert run["coverage"]["coverage_sha256"] == saved_input_sha
    assert "external_review_terminal_failed" in run["coverage"]["reason_codes"]
    assert len(events) == 1


@pytest.mark.parametrize(
    (
        "case",
        "started",
        "terminal_status",
        "terminal_reason",
        "run_mode",
        "expected_status",
        "expected_route",
    ),
    [
        (
            "started_sandbox_timeout",
            True,
            "failed",
            "sandbox_timeout",
            "runtime_failed",
            "rejected",
            "auto_reject",
        ),
        (
            "started_failed_other_reason",
            True,
            "failed",
            "runtime_target_incomplete",
            "runtime_failed",
            "rejected",
            "auto_reject",
        ),
        (
            "started_queue_timeout_after_dequeue",
            True,
            "failed",
            "queue_timeout",
            "runtime_failed",
            "rejected",
            "auto_reject",
        ),
        (
            "started_execution_timeout",
            True,
            "execution_timeout",
            "execution_timeout",
            "runtime_failed",
            "rejected",
            "auto_reject",
        ),
        (
            "unstarted_queue_timeout_status",
            False,
            "queue_timeout",
            "queue_timeout",
            "all_skipped",
            "pending_review",
            "manual_review",
        ),
        (
            "unstarted_queue_timeout_failed_status",
            False,
            "failed",
            "queue_timeout",
            "all_skipped",
            "pending_review",
            "manual_review",
        ),
        (
            "auto_approve_blocks_failed",
            True,
            "failed",
            "sandbox_timeout",
            "clean",
            "pending_review",
            "manual_review",
        ),
        (
            "auto_approve_blocks_queue_timeout",
            False,
            "failed",
            "queue_timeout",
            "clean",
            "pending_review",
            "manual_review",
        ),
        (
            "auto_approve_blocks_execution_timeout",
            True,
            "execution_timeout",
            "execution_timeout",
            "clean",
            "pending_review",
            "manual_review",
        ),
        (
            "auto_approve_blocks_external_review_timeout",
            True,
            "external_review_timeout",
            "external_review_timeout",
            "clean",
            "pending_review",
            "manual_review",
        ),
    ],
)
def test_fail_closed_terminal_guard_narrowed_to_unstarted_queue_timeout(
    tmp_path: Path,
    case: str,
    started: bool,
    terminal_status: str,
    terminal_reason: str,
    run_mode: str,
    expected_status: str,
    expected_route: str,
) -> None:
    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        repository, artifact, policy, _ = await _repository_fixture(auto_approve=True)
        context_policy = deepcopy(policy)
        context_policy["policy"]["routing"]["degraded_action"] = "fail_closed"

        if run_mode == "runtime_failed":
            for value in repository.runs.values():
                if value["type"] == "runtime":
                    value["status"] = "failed"
                    value["error_code"] = "sandbox_timeout"
                    value["coverage"]["outcome"] = "failed"
                    value["coverage"]["complete"] = False
        elif run_mode == "all_skipped":
            for value in repository.runs.values():
                if value["type"] != "routing":
                    value["status"] = "cancelled"
                    value["coverage"]["outcome"] = "skipped"
                    value["coverage"]["complete"] = False

        now = datetime.now(UTC)
        req_id = f"xrv-{case}"
        repository.external_review_requests[req_id] = {
            "request_id": req_id,
            "artifact_id": artifact["id"],
            "attempt": 1,
            "policy_version_id": policy["id"],
            "request_state": "terminal",
            "phase": "failed",
            "terminal_status": terminal_status,
            "terminal_reason": terminal_reason,
            "started_at": now.isoformat() if started else None,
            "finished_at": now.isoformat(),
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }

        raw_eval = RoutingEvaluator().evaluate(
            artifact=artifact,
            policy=ReviewPolicyV1.model_validate(context_policy["policy"]),
            runs=await repository.list_review_runs(artifact["id"], include_shadow=True),
            findings=await repository.list_findings(artifact["id"]),
            auto_approve_enabled=True,
        )
        if run_mode == "clean":
            assert raw_eval.kind is RouteKind.AUTO_APPROVE
        else:
            assert raw_eval.kind is RouteKind.AUTO_REJECT
            assert "policy_fail_closed" in raw_eval.reason_codes

        current = await repository.get_artifact(artifact["id"])
        assert current is not None
        outcome = await RoutingStage(auto_approve_enabled=True).execute(
            _stage_context(
                repository,
                LocalArtifactStorage(tmp_path, "https://cdn.example.test"),
                current,
                context_policy,
            )
        )
        assert outcome.kind is StageOutcomeKind.COMPLETED
        after = await repository.get_artifact(artifact["id"])
        assert after is not None
        routing_runs = [
            run
            for run in await repository.list_review_runs(artifact["id"], include_shadow=True)
            if run["type"] == "routing"
        ]
        assert len(routing_runs) == 1 and routing_runs[0]["status"] == "succeeded"
        return after, routing_runs[0]["coverage"]

    after, coverage = asyncio.run(scenario())
    assert after["review_status"] == expected_status
    assert coverage["route"] == expected_route
    reasons = coverage["reason_codes"]
    if expected_route == "manual_review" and run_mode != "clean":
        assert "policy_fail_closed" not in reasons
        assert "external_review_terminal_failed" in reasons
    if expected_route == "auto_reject":
        assert "policy_fail_closed" in reasons
        assert "external_review_terminal_failed" not in reasons
