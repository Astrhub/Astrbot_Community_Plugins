"""Backend extension tests for pyright side checks, OSV origin routing, and reviewer heartbeats."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, get_args
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from app.artifacts.external_review import (
    build_external_review_request_record,
    build_retry_request,
)
from app.artifacts.external_review_contract import (
    CheckId,
    ReportFinding,
    ReviewReport,
    ReviewerHeartbeat,
    ReviewRequest,
)
from app.artifacts.external_review_evidence import (
    _materialize_finding,
    heartbeat_to_worker_payload,
    materialize_review_report,
    project_external_review_status,
)
from app.artifacts.models import ReviewRunType
from app.artifacts.observability import normalize_worker_heartbeat
from app.artifacts.policy import parse_review_policy, review_policy_sha256
from app.artifacts.policy_service import check_external_reviewer_readiness
from app.artifacts.redaction import redact_llm_text
from app.artifacts.repository import InMemoryArtifactRepository
from app.artifacts.routing_evaluator import RouteKind, RoutingEvaluator
from app.artifacts.runtime import (
    ArtifactRuntime,
    _resolved_tool_health,
    _worker_health_projection,
)
from app.artifacts.schemas import (
    PublicExternalReviewStatus,
    PublicReviewFinding,
    PublicReviewRun,
    ReviewOperationsResponse,
)
from app.artifacts.service import public_review_finding, public_review_run
from app.config import Settings, load_settings
from external_review_peer import (
    LocalExternalReviewPeer,
    _build_coverage,
    build_outcome_report,
    generate_test_keypair,
)
from test_artifact_orchestration import _external_settings

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
CUR_SHA = "3" * 64
CUR_TREE = "4" * 64
CUR_SIZE = 1234
FILE_SHA = "c" * 64
POLICY_ID = "pol_ext_1"
ARTIFACT_ID = "art_ext_1"


def _external_runtime_settings(*, auto_approve_enabled: bool = False) -> Settings:
    return replace(
        load_settings({}),
        market_review_mode="external",
        market_review_mode_explicit=False,
        market_review_auto_approve_enabled=auto_approve_enabled,
    )


def _policy_payload(
    *,
    stages: list[str] | None = None,
    auto_approve: bool = True,
    manual_review_at: str = "medium",
    deterministic_reject_at: str = "high",
) -> dict[str, Any]:
    return {
        "schema_version": "1",
        "required_stages": stages
        or ["archive_verify", "static", "runtime", "dependency", "triage_small_llm"],
        "runtime_targets": [{"astrbot": "4.26.6", "python": "3.12"}],
        "limits": {"cpu": 1, "memory_mb": 768, "pids": 128, "timeout_seconds": 120},
        "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
        "llm": {"enabled": False},
        "malware": {"clamav": False},
        "dependency": {"enabled": True},
        "routing": {
            "auto_approve": auto_approve,
            "manual_review_at": manual_review_at,
            "deterministic_reject_at": deterministic_reject_at,
            "require_complete_coverage": True,
        },
    }


def _artifact() -> dict[str, Any]:
    return {
        "id": ARTIFACT_ID,
        "plugin_id": "plugin_ext_1",
        "version": "v2.0.0",
        "normalized_version": "2.0.0",
        "archive_sha256": CUR_SHA,
        "tree_sha256": CUR_TREE,
        "size_bytes": CUR_SIZE,
        "quarantine_key": "quarantine/ext-current.zip",
        "source_type": "upload",
        "policy_version_id": POLICY_ID,
    }


def _request_row(policy_payload: dict[str, Any]) -> dict[str, Any]:
    return build_external_review_request_record(
        artifact=_artifact(),
        plugin={"name": "astrbot_plugin_demo", "repo": "https://github.com/a/p"},
        precheck_run={"raw_result": {"metadata": {"name": "astrbot_plugin_demo"}}},
        policy_row={"id": POLICY_ID, "policy": policy_payload},
        base_artifact=None,
        settings=_external_settings(),
        full_review_required=False,
        now=NOW,
    )


def test_external_review_request_propagates_ocr_token_budget() -> None:
    default_wire = ReviewRequest.model_validate_json(
        bytes(_request_row(_policy_payload())["request_body"])
    )
    assert default_wire.technical_context.ocr_policy.max_tokens_budget == 100_000

    legacy_omitted = _policy_payload()
    legacy_omitted["ocr"] = {"mode": "optional"}
    legacy_omitted_wire = ReviewRequest.model_validate_json(
        bytes(_request_row(legacy_omitted)["request_body"])
    )
    assert legacy_omitted_wire.technical_context.ocr_policy.max_tokens_budget == 100_000

    legacy_30k = _policy_payload()
    legacy_30k["ocr"] = {"mode": "optional", "max_tokens_budget": 30_000}
    legacy_30k_wire = ReviewRequest.model_validate_json(
        bytes(_request_row(legacy_30k)["request_body"])
    )
    assert legacy_30k_wire.technical_context.ocr_policy.max_tokens_budget == 30_000

    configured = _policy_payload()
    configured["ocr"] = {"mode": "optional", "max_tokens_budget": 120_000}
    configured_wire = ReviewRequest.model_validate_json(
        bytes(_request_row(configured)["request_body"])
    )
    assert configured_wire.technical_context.ocr_policy.max_tokens_budget == 120_000


def _materialize(
    row: Mapping[str, Any],
    report: ReviewReport,
    policy_payload: Mapping[str, Any],
    precheck_selection_data: Mapping[str, Any] | None = None,
):
    return materialize_review_report(
        report=report,
        request_row=row,
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        artifact_files=[
            {"id": "file_main", "path": "main.py", "sha256": FILE_SHA, "line_count": 50}
        ],
        precheck_selection_data=dict(precheck_selection_data or {}),
    )


async def _persist_report(
    row: Mapping[str, Any],
    report: ReviewReport,
    policy_payload: Mapping[str, Any],
    precheck_selection_data: Mapping[str, Any] | None = None,
) -> tuple[InMemoryArtifactRepository, list[dict[str, Any]], list[dict[str, Any]]]:
    evidence = _materialize(row, report, policy_payload, precheck_selection_data)
    repo = InMemoryArtifactRepository()
    repo.artifacts[ARTIFACT_ID] = {**_artifact(), "review_status": "scanning"}
    req_key = str(row["request_id"])
    repo.external_review_requests[req_key] = {
        **copy.deepcopy(dict(row)),
        "request_state": "active",
        "phase": "queued",
        "last_sequence": 0,
        "started_at": None,
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
    }
    raw_body = json.dumps(
        report.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    applied = await repo.apply_external_review_report(
        request_id=req_key,
        attempt=int(row["attempt"]),
        sequence=report.sequence,
        status=report.status.value,
        raw_body=raw_body,
        body_sha256=hashlib.sha256(raw_body).hexdigest(),
        report=report.model_dump(mode="json"),
        evidence=evidence,
        now=NOW + timedelta(minutes=6),
    )
    assert applied["applied"] is True, applied
    runs = await repo.list_review_runs(ARTIFACT_ID, include_shadow=True)
    findings = await repo.list_findings(ARTIFACT_ID)
    return repo, runs, findings


def _pyright_check_dict(status: str = "completed") -> dict[str, Any]:
    return {
        "id": "pyright_typecheck",
        "status": status,
        "duration_ms": 2800,
        "version": "pyright-1.1.410",
        "reason": "" if status == "completed" else f"pyright_{status}",
        "evidence": {
            "mode": "basic",
            "config_source": "default_basic",
            "venv_mode": "runtime_venv",
            "checked_file_count": 7,
            "error_count": 3,
            "warning_count": 4,
            "information_count": 5,
            "truncated": True,
            "config_warnings": ["config upgraded to basic"],
        },
    }


def _advisory_check_dict(status: str = "completed") -> dict[str, Any]:
    return {
        "id": "future_check_v2",
        "status": status,
        "duration_ms": 430,
        "version": "future-check-2.0",
        "reason": "" if status == "completed" else "future_check_degraded",
        "evidence": {
            "provider": "private-provider-name",
            "prompt": "private prompt content",
            "summary": {"recommendation": "review later"},
        },
    }


def _pyright_finding_dict() -> dict[str, Any]:
    return {
        "check_id": "pyright_typecheck",
        "rule_id": "reportGeneralTypeIssues",
        "severity": "info",
        "category": "typecheck",
        "message": "Type annotation differs from inferred type.",
        "suggestion": "",
        "path": "main.py",
        "line_start": 3,
        "line_end": 3,
        "file_sha256": FILE_SHA,
        "evidence_excerpt": "str vs int",
        "deterministic": True,
        "confidence": None,
    }


def _osv_finding_dict(
    target: Mapping[str, Any],
    *,
    severity: str,
    rule_id: str,
    origin: str | None,
) -> dict[str, Any]:
    finding: dict[str, Any] = {
        "check_id": "osv_dependency",
        "rule_id": rule_id,
        "severity": severity,
        "category": "dependency",
        "message": f"{rule_id} advisory finding.",
        "suggestion": "",
        "deterministic": True,
        "target": copy.deepcopy(dict(target)),
        "advisory_id": rule_id,
        "package_name": "pillow" if origin == "framework" else "requests",
        "package_version": "13.0.0" if origin == "framework" else "2.31.0",
    }
    if origin is not None:
        finding["dependency_origin"] = origin
    return finding


def _clean_report_with_extensions(
    row: Mapping[str, Any],
    *,
    pyright_status: str = "completed",
    include_pyright: bool = True,
    osv_findings: list[dict[str, Any]] | None = None,
    osv_counts: dict[str, int] | None = None,
    omit_osv_attribution: bool = False,
) -> ReviewReport:
    wire = ReviewRequest.model_validate_json(bytes(row["request_body"]))
    base = build_outcome_report(
        "clean_pass",
        request=wire,
        scope="full",
        sequence=2,
        now=NOW + timedelta(minutes=5),
        finding_file_sha256=FILE_SHA,
    )
    data = base.model_dump(mode="json")
    osv_target: dict[str, Any] | None = None
    for check in data["checks"]:
        if check["id"] == "osv_dependency" and omit_osv_attribution:
            for key in (
                "framework_package_count",
                "plugin_package_count",
                "framework_vulnerability_count",
                "plugin_vulnerability_count",
            ):
                check["evidence"].pop(key, None)
        if check["id"] == "osv_dependency" and osv_counts is not None:
            check["evidence"].update(osv_counts)
        if check["id"] == "osv_dependency" and osv_target is None:
            osv_target = copy.deepcopy(check["target"])
    if include_pyright:
        data["checks"].append(_pyright_check_dict(pyright_status))
        data["findings"].append(_pyright_finding_dict())
    if osv_findings:
        assert osv_target is not None
        for item in osv_findings:
            data["findings"].append(
                _osv_finding_dict(
                    osv_target,
                    severity=item["severity"],
                    rule_id=item["rule_id"],
                    origin=item.get("dependency_origin"),
                )
            )

    coverage = data["coverage"]
    for bucket in ("completed", "blocked", "skipped", "degraded", "failed"):
        coverage[bucket] = list(
            dict.fromkeys(c["id"] for c in data["checks"] if c["status"] == bucket)
        )
    coverage["complete"] = all(
        item in coverage["completed"] for item in coverage["required_checks"]
    )
    return ReviewReport.model_validate(data)


def _required_checks(report: ReviewReport) -> tuple[CheckId, ...]:
    coverage = report.coverage
    assert coverage is not None
    return coverage.required_checks


# ==============================================================================
# 心跳与组件时间戳映射
# ==============================================================================


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _heartbeat(**overrides: Any) -> ReviewerHeartbeat:
    base: dict[str, Any] = {
        "schema_version": "1.2",
        "reviewer_id": "rev-ext-1",
        "instance_id": "inst-ext-1",
        "heartbeat_id": "hb-ext-1",
        "sampled_at": NOW,
        "capacity": 4,
        "active_count": 1,
        "queue_length": 2,
        "tool_versions": {
            "reviewer": "1.2.0",
            "static": "1.0",
            "yara": "4.5.1",
            "osv": "0.9.2",
            "pyright": "1.1.410",
            "clamav": "9.9",
        },
        "ready": True,
        "reason": "",
        "ruleset_updated_at": NOW - timedelta(hours=2),
    }
    base.update(overrides)
    return ReviewerHeartbeat.model_validate(base)


def test_heartbeat_maps_component_timestamps_and_pyright_tool() -> None:
    ruleset_ts = NOW - timedelta(hours=2)
    yara_ts = NOW - timedelta(minutes=5)
    osv_ts = NOW - timedelta(minutes=12)
    py_ts = NOW - timedelta(minutes=20)
    hb = _heartbeat(
        ruleset_updated_at=ruleset_ts,
        component_data_updated_at={
            "yara_offline": yara_ts,
            "osv_dependency": osv_ts,
            "pyright": py_ts,
            "unknown": NOW - timedelta(days=3),
            "clamav": NOW - timedelta(days=3),
        },
    )
    payload = heartbeat_to_worker_payload(hb, ttl_seconds=60)
    components = payload["components"]
    assert payload["ruleset_updated_at"] == _iso(ruleset_ts)
    assert "clamav" not in components
    assert "unknown" not in components

    assert components["yara_offline"]["data_updated_at"] == _iso(yara_ts)
    assert components["osv_dependency"]["data_updated_at"] == _iso(osv_ts)
    assert components["pyright_typecheck"]["data_updated_at"] == _iso(py_ts)
    assert components["pyright_typecheck"]["version"] == "1.1.410"
    for name in ("yara_offline", "osv_dependency", "pyright_typecheck"):
        assert components[name]["data_updated_at_independent"] is True

    # 存储层入库时会再次调用 normalize_worker_heartbeat，字段必须完整保留。
    normalized = normalize_worker_heartbeat(**payload)
    for name, expected in (
        ("yara_offline", yara_ts),
        ("osv_dependency", osv_ts),
        ("pyright_typecheck", py_ts),
    ):
        assert normalized["components"][name]["data_updated_at"] == _iso(expected)
        assert normalized["components"][name]["data_updated_at_independent"] is True

    repo = InMemoryArtifactRepository()
    stored = asyncio.run(repo.upsert_review_worker_heartbeat(**payload))
    assert stored["applied"] is True
    stored_row = asyncio.run(repo.list_review_worker_heartbeats(100))[0]
    assert stored_row["components"]["yara_offline"]["data_updated_at"] == _iso(yara_ts)
    assert stored_row["components"]["osv_dependency"]["data_updated_at"] == _iso(osv_ts)
    assert stored_row["components"]["pyright_typecheck"]["data_updated_at"] == _iso(py_ts)


def test_heartbeat_legacy_fallback_vs_partial_component_map() -> None:
    ruleset_ts = NOW - timedelta(minutes=30)
    yara_ts = NOW - timedelta(minutes=3)

    legacy = heartbeat_to_worker_payload(_heartbeat(ruleset_updated_at=ruleset_ts), ttl_seconds=60)[
        "components"
    ]
    for name in ("yara_offline", "osv_dependency"):
        assert legacy[name]["data_updated_at"] == _iso(ruleset_ts)
        assert "data_updated_at_independent" not in legacy[name]
    assert "pyright_typecheck" in legacy

    # 非空字典只写 yara_offline：osv_dependency 不得借用 ruleset_updated_at。
    partial = heartbeat_to_worker_payload(
        _heartbeat(
            ruleset_updated_at=ruleset_ts,
            component_data_updated_at={"yara_offline": yara_ts},
        ),
        ttl_seconds=60,
    )["components"]
    assert partial["yara_offline"]["data_updated_at"] == _iso(yara_ts)
    assert partial["osv_dependency"]["data_updated_at"] == ""
    assert partial["osv_dependency"]["data_updated_at_independent"] is True

    # 工具别名映射（osv / yara / pyright_typecheck）。
    alias_map = heartbeat_to_worker_payload(
        _heartbeat(component_data_updated_at={"yara": yara_ts, "osv": osv_ts_from(yara_ts)}),
        ttl_seconds=60,
    )["components"]
    assert alias_map["yara_offline"]["data_updated_at"] == _iso(yara_ts)


def osv_ts_from(dt: datetime) -> datetime:
    return dt + timedelta(minutes=1)


# ==============================================================================
# 单实例就绪判定
# ==============================================================================


def _readiness_policy():
    policy = parse_review_policy(
        {
            "schema_version": "1",
            "required_stages": ["static", "yara", "dependency"],
            "runtime_targets": [],
            "limits": {"cpu": 1, "memory_mb": 768, "pids": 128, "timeout_seconds": 120},
            "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
            "llm": {"enabled": False},
            "malware": {
                "clamav": False,
                "yara_ruleset": "bundle-2026-12",
                "max_database_age_hours": 24,
            },
            "dependency": {"enabled": True, "max_data_age_hours": 24},
            "routing": {"auto_approve": False, "manual_review_at": "medium"},
        }
    )
    return policy


def _instance_row(
    hb: ReviewerHeartbeat,
    *,
    live: bool = True,
) -> dict[str, Any]:
    return {**heartbeat_to_worker_payload(hb, ttl_seconds=60), "live": live}


class _StaticHeartbeatRepo(InMemoryArtifactRepository):
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        super().__init__()
        self._rows = rows

    async def list_review_worker_heartbeats(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._rows


def _readiness_codes(rows: list[dict[str, Any]]) -> list[str]:
    issues = asyncio.run(
        check_external_reviewer_readiness(
            _StaticHeartbeatRepo(rows),
            _readiness_policy(),
            now=NOW,
        )
    )
    return [str(issue["code"]) for issue in issues]


def test_readiness_single_instance_independent_timestamps_pass() -> None:
    row = _instance_row(
        _heartbeat(
            ruleset_updated_at=NOW - timedelta(hours=72),
            component_data_updated_at={
                "yara_offline": NOW - timedelta(hours=1),
                "osv": NOW - timedelta(hours=2),
            },
        )
    )
    assert _readiness_codes([row]) == []

    offline = _instance_row(_heartbeat(ready=False, reason="maintenance"), live=False)
    codes = _readiness_codes([offline])
    assert codes == ["external_reviewer_heartbeat_stale"]


def test_readiness_never_combines_capabilities_or_freshness_across_instances() -> None:
    missing_osv = _instance_row(
        _heartbeat(
            instance_id="inst-a",
            reviewer_id="rev-a",
            tool_versions={"reviewer": "1", "static": "1", "yara": "4.5"},
            component_data_updated_at={"yara_offline": NOW - timedelta(minutes=5)},
        )
    )
    missing_yara = _instance_row(
        _heartbeat(
            instance_id="inst-b",
            reviewer_id="rev-b",
            tool_versions={"reviewer": "1", "static": "1", "osv": "0.9"},
            component_data_updated_at={"osv_dependency": NOW - timedelta(minutes=5)},
        )
    )
    for pair in ([missing_osv, missing_yara], [missing_yara, missing_osv]):
        codes = _readiness_codes(pair)
        assert len(codes) == 1
        assert codes[0] in {"osv_dependency_missing", "yara_offline_missing"}

    not_ready_yara = _instance_row(
        _heartbeat(
            instance_id="inst-c",
            reviewer_id="rev-c",
            tool_versions={"reviewer": "1", "static": "1", "yara": "4.5", "osv": "0.9"},
        )
    )
    not_ready_yara["components"]["yara_offline"] = {
        "ready": False,
        "reason": "",
        "version": "4.5",
        "data_updated_at": _iso(NOW - timedelta(minutes=5)),
    }
    codes = _readiness_codes([missing_osv, not_ready_yara])
    assert len(codes) == 1
    assert codes[0] in {"osv_dependency_missing", "yara_offline_not_ready"}

    # A 全组件具备但 yara 过期，B yara 新鲜但缺 osv：不能拼接出通过结果。
    stale_yara_a = _instance_row(
        _heartbeat(
            instance_id="inst-stale-yara",
            reviewer_id="rev-stale-yara",
            component_data_updated_at={
                "yara_offline": NOW - timedelta(hours=30),
                "osv_dependency": NOW - timedelta(minutes=5),
            },
        )
    )
    fresh_yara_b = _instance_row(
        _heartbeat(
            instance_id="inst-no-osv",
            reviewer_id="rev-no-osv",
            tool_versions={"reviewer": "1", "static": "1", "yara": "4.5"},
            component_data_updated_at={"yara_offline": NOW - timedelta(minutes=5)},
        )
    )
    for pair in ([stale_yara_a, fresh_yara_b], [fresh_yara_b, stale_yara_a]):
        codes = _readiness_codes(pair)
        assert codes != []
        assert len(codes) == 1
        assert codes[0] in {"yara_offline_data_stale", "osv_dependency_missing"}

    # 增加一台自身完整达标的实例后应立即通过。
    full_c = _instance_row(
        _heartbeat(
            instance_id="inst-full",
            reviewer_id="rev-full",
            component_data_updated_at={
                "yara_offline": NOW - timedelta(minutes=10),
                "osv_dependency": NOW - timedelta(minutes=10),
            },
        )
    )
    assert _readiness_codes([missing_osv, missing_yara, full_c]) == []


def test_readiness_component_map_declared_disables_ruleset_fallback_only_on_that_row() -> None:
    partial_map = _instance_row(
        _heartbeat(
            ruleset_updated_at=NOW - timedelta(minutes=5),
            component_data_updated_at={"yara_offline": NOW - timedelta(minutes=5)},
        )
    )
    assert _readiness_codes([partial_map]) == ["osv_dependency_data_unknown"]

    legacy_same_ruleset = _instance_row(
        _heartbeat(
            ruleset_updated_at=NOW - timedelta(minutes=5),
            component_data_updated_at={},
        )
    )
    assert _readiness_codes([legacy_same_ruleset]) == []

    # 第二台旧心跳实例的 ruleset_updated_at 新鲜，也不能借给第一台非空字典行。
    legacy_no_osv = _instance_row(
        _heartbeat(
            instance_id="inst-legacy",
            reviewer_id="rev-legacy",
            ruleset_updated_at=NOW - timedelta(minutes=2),
            tool_versions={"reviewer": "1", "osv": "0.9"},
        )
    )
    codes = _readiness_codes([partial_map, legacy_no_osv])
    assert codes == ["osv_dependency_data_unknown"]


def test_readiness_freshness_bounds_and_missing_vs_unknown_distinction() -> None:
    stale_yara = _instance_row(
        _heartbeat(
            ruleset_updated_at=NOW - timedelta(minutes=1),
            component_data_updated_at={
                "yara_offline": NOW - timedelta(hours=25),
                "osv_dependency": NOW - timedelta(minutes=5),
            },
        )
    )
    assert _readiness_codes([stale_yara]) == ["yara_offline_data_stale"]

    future_yara = _instance_row(
        _heartbeat(
            component_data_updated_at={
                "yara_offline": NOW + timedelta(minutes=10),
                "osv_dependency": NOW - timedelta(minutes=5),
            },
        )
    )
    assert _readiness_codes([future_yara]) == ["yara_offline_data_stale"]

    grace_yara = _instance_row(
        _heartbeat(
            component_data_updated_at={
                "yara_offline": NOW + timedelta(minutes=4),
                "osv_dependency": NOW - timedelta(minutes=5),
            },
        )
    )
    assert _readiness_codes([grace_yara]) == []

    missing_component = _instance_row(
        _heartbeat(
            ruleset_updated_at=NOW - timedelta(minutes=1),
            tool_versions={"reviewer": "1", "static": "1", "yara": "4.5"},
        )
    )
    assert _readiness_codes([missing_component]) == ["osv_dependency_missing"]


# ==============================================================================
# pyright 物化与路由
# ==============================================================================


def test_pyright_materializes_side_run_fields_and_info_findings() -> None:
    policy_payload = _policy_payload()
    row = _request_row(policy_payload)
    wire = ReviewRequest.model_validate_json(bytes(row["request_body"]))
    assert CheckId.PYRIGHT_TYPECHECK not in wire.technical_context.required_checks

    report = _clean_report_with_extensions(row, pyright_status="completed")
    repo, runs, findings = asyncio.run(_persist_report(row, report, policy_payload))

    py_runs = [r for r in runs if r["type"] == "pyright_typecheck"]
    assert len(py_runs) == 1
    py_run = py_runs[0]
    assert py_run["tool_name"] == "pyright"
    assert ReviewRunType.PYRIGHT_TYPECHECK.value == "pyright_typecheck"
    assert "pyright_typecheck" in get_args(PublicReviewRun.model_fields["type"].annotation)

    for container in (py_run["coverage"], py_run["raw_result"]):
        assert container["mode"] == "basic"
        assert container["config_source"] == "default_basic"
        assert container["venv_mode"] == "runtime_venv"
        assert container["checked_file_count"] == 7
        assert container["error_count"] == 3
        assert container["warning_count"] == 4
        assert container["information_count"] == 5
        assert container["truncated"] is True
        assert container["config_warnings"] == ["config upgraded to basic"]
        assert container["outcome"] == "completed"
        assert container["complete"] is True
        assert container["stage_name"] == "pyright_typecheck"
        assert container["error_code"] == ""

    pub_run = public_review_run(py_run)
    PublicReviewRun.model_validate(pub_run)
    assert pub_run["label"] == "静态类型侧照（不参与审核）"
    assert pub_run["advisory"] is True
    assert pub_run["type"] == "pyright_typecheck"

    py_findings = [f for f in findings if f["run_id"] == py_run["id"]]
    assert len(py_findings) == 1
    py_finding = py_findings[0]
    assert py_finding["severity"] == "info"
    assert py_finding["deterministic"] is True
    assert py_finding["source"] == "static"
    assert py_finding["metadata"]["advisory_side_check"] is True
    pub_finding = public_review_finding(py_finding)
    PublicReviewFinding.model_validate(pub_finding)
    assert pub_finding["advisory"] is True
    assert pub_finding["label"] == "自动审查建议"

    # 仓储中持久化记录与查询读取一致（非仅靠物化内存字典）。
    assert repo.runs[py_run["id"]]["tool_name"] == "pyright"


@pytest.mark.parametrize(
    "pyright_status", ["completed", "degraded", "failed", "skipped", "blocked"]
)
def test_pyright_side_check_never_blocks_auto_approve_or_enters_required_units(
    pyright_status: str,
) -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    report = _clean_report_with_extensions(row, pyright_status=pyright_status)
    evidence = _materialize(row, report, policy_payload)
    assert evidence.verification_issues == []

    py_runs = [r for r in evidence.runs if r["type"] == "pyright_typecheck"]
    assert len(py_runs) == 1
    py_run_id = str(py_runs[0]["id"])

    policy = parse_review_policy(policy_payload)
    result = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=policy,
        runs=evidence.runs,
        findings=evidence.findings,
        auto_approve_enabled=True,
    )
    assert result.kind is RouteKind.AUTO_APPROVE
    assert result.target_status == "approved"
    assert result.complete is True
    assert result.reason_codes == ("all_auto_approve_gates_passed",)
    assert result.risk_level == "none"
    assert py_run_id not in result.input_run_ids
    assert all(
        unit["run_type"] != "pyright_typecheck" for unit in result.coverage["required_units"]
    )
    assert "pyright_typecheck" not in result.coverage["missing_units"]


def test_unknown_advisory_check_materializes_and_hides_internal_evidence() -> None:
    policy_payload = _policy_payload()
    row = _request_row(policy_payload)
    base_report = _clean_report_with_extensions(row)
    payload = base_report.model_dump(mode="json")
    payload["advisory_checks"] = [_advisory_check_dict()]
    report = ReviewReport.model_validate(payload)

    repo, runs, _ = asyncio.run(_persist_report(row, report, policy_payload))
    advisory_runs = [run for run in runs if run["type"] == ReviewRunType.LLM_SUMMARY.value]
    assert len(advisory_runs) == 1
    advisory_run = advisory_runs[0]
    assert advisory_run["coverage"]["advisory_check_id"] == "future_check_v2"
    assert advisory_run["coverage"]["stage_name"] == "advisory"
    assert advisory_run["tool_version"] == "future-check-2.0"
    assert advisory_run["raw_result"]["evidence"]["provider"] == "private-provider-name"
    assert repo.runs[advisory_run["id"]]["raw_result"] == advisory_run["raw_result"]

    projected = public_review_run(advisory_run, include_diagnostics=True)
    PublicReviewRun.model_validate(projected)
    assert projected["type"] == ReviewRunType.LLM_SUMMARY.value
    assert projected["label"] == "自动审查建议"
    assert projected["advisory"] is True
    serialized = json.dumps(projected, ensure_ascii=False)
    assert "private-provider-name" not in serialized
    assert "private prompt content" not in serialized


def test_advisory_degraded_does_not_change_completed_routing_gates() -> None:
    policy_payload = _policy_payload()
    row = _request_row(policy_payload)
    base_report = _clean_report_with_extensions(row)
    base_evidence = _materialize(row, base_report, policy_payload)
    policy = parse_review_policy(policy_payload)
    base_result = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=policy,
        runs=base_evidence.runs,
        findings=base_evidence.findings,
        auto_approve_enabled=True,
    )

    payload = base_report.model_dump(mode="json")
    payload["advisory_checks"] = [_advisory_check_dict("degraded")]
    report = ReviewReport.model_validate(payload)
    evidence = _materialize(row, report, policy_payload)
    result = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=policy,
        runs=evidence.runs,
        findings=evidence.findings,
        auto_approve_enabled=True,
    )

    assert report.status.value == "completed"
    assert report.coverage is not None and report.coverage.complete is True
    assert result.kind is base_result.kind is RouteKind.AUTO_APPROVE
    assert result.target_status == base_result.target_status == "approved"
    assert result.reason_codes == base_result.reason_codes == ("all_auto_approve_gates_passed",)
    assert result.input_run_ids == base_result.input_run_ids
    assert all(
        item["run_type"] != ReviewRunType.LLM_SUMMARY.value
        for item in result.coverage["required_units"]
    )


# ==============================================================================
# OSV 来源归因与计数
# ==============================================================================


def test_osv_counts_preserved_in_run_coverage_and_raw_result() -> None:
    policy_payload = _policy_payload()
    row = _request_row(policy_payload)
    counts = {
        "framework_package_count": 10,
        "plugin_package_count": 32,
        "vulnerability_count": 3,
        "framework_vulnerability_count": 2,
        "plugin_vulnerability_count": 1,
    }
    report = _clean_report_with_extensions(
        row,
        osv_counts=counts,
        osv_findings=[
            {
                "severity": "medium",
                "rule_id": "GHSA-fw-count-1",
                "dependency_origin": "framework",
            },
            {
                "severity": "medium",
                "rule_id": "GHSA-fw-count-2",
                "dependency_origin": "framework",
            },
            {
                "severity": "medium",
                "rule_id": "GHSA-pg-count-1",
                "dependency_origin": "plugin",
            },
        ],
    )
    evidence = _materialize(row, report, policy_payload)
    assert evidence.verification_issues == []
    dep_runs = [
        r
        for r in evidence.runs
        if str(r["type"]) == "dependency" and not r["coverage"].get("shadow")
    ]
    assert dep_runs
    matched = [
        r
        for r in dep_runs
        if r["coverage"].get("framework_package_count") == 10
        and r["raw_result"].get("plugin_vulnerability_count") == 1
    ]
    assert matched
    for container in (matched[0]["coverage"], matched[0]["raw_result"]):
        for key, value in counts.items():
            assert container[key] == value


def test_framework_baseline_findings_preserved_but_excluded_from_route_and_risk() -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    fw_target_findings = [
        {
            "severity": "medium",
            "rule_id": "GHSA-framework-medium",
            "dependency_origin": "framework",
        },
        {
            "severity": "critical",
            "rule_id": "GHSA-framework-critical",
            "dependency_origin": "framework",
        },
    ]
    report = _clean_report_with_extensions(row, osv_findings=fw_target_findings)
    repo, runs, findings = asyncio.run(_persist_report(row, report, policy_payload))

    fw_findings = [f for f in findings if f["rule_id"].startswith("GHSA-framework-")]
    assert len(fw_findings) == 2
    for finding in fw_findings:
        assert finding["metadata"]["origin"] == "framework"
        assert finding["metadata"]["framework_baseline"] is True
        assert finding["correlation"]["dependency"]["origin"] == "framework"
        assert finding["status"] == "open"

    policy = parse_review_policy(policy_payload)
    result = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=policy,
        runs=runs,
        findings=findings,
        auto_approve_enabled=True,
    )
    assert result.kind is RouteKind.AUTO_APPROVE
    assert result.risk_level == "none"
    summary = result.coverage["finding_summary"]
    assert summary["framework_baseline_count"] == 2
    assert summary["deterministic_blocker_count"] == 0
    assert summary["manual_count"] == 0
    # 保留展示：框架基线仍在 open 列表中（计入 open_count）。
    assert summary["open_count"] == 3
    assert {f["fingerprint"] for f in fw_findings} <= set(result.input_fingerprints)
    assert {f["rule_id"] for f in findings if f["rule_id"].startswith("GHSA-framework-")} == {
        "GHSA-framework-medium",
        "GHSA-framework-critical",
    }
    assert sum(len(items) for items in repo.findings.values()) == len(findings)


@pytest.mark.parametrize("origin", ["plugin", None])
def test_plugin_and_unlabeled_origin_vulnerabilities_still_gate_route(
    origin: str | None,
) -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)

    medium_report = _clean_report_with_extensions(
        row,
        osv_findings=[
            {
                "severity": "medium",
                "rule_id": f"GHSA-medium-{origin}",
                "dependency_origin": origin,
            }
        ],
    )
    _, runs, findings = asyncio.run(_persist_report(row, medium_report, policy_payload))
    medium_finding = next(f for f in findings if f["rule_id"] == f"GHSA-medium-{origin}")
    if origin is not None:
        assert medium_finding["metadata"]["origin"] == origin
        assert medium_finding["correlation"]["dependency"]["origin"] == origin
    else:
        assert "origin" not in medium_finding["metadata"]
        assert medium_finding["correlation"].get("dependency", {}).get("origin") is None

    policy = parse_review_policy(policy_payload)
    medium_result = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=policy,
        runs=runs,
        findings=findings,
        auto_approve_enabled=True,
    )
    assert medium_result.kind is RouteKind.MANUAL_REVIEW
    assert "finding_requires_manual_review" in medium_result.reason_codes
    assert medium_result.risk_level == "medium"
    assert medium_result.coverage["finding_summary"]["framework_baseline_count"] == 0

    high_report = _clean_report_with_extensions(
        row,
        osv_findings=[
            {
                "severity": "high",
                "rule_id": f"GHSA-high-{origin}",
                "dependency_origin": origin,
            }
        ],
    )
    _, high_runs, high_findings = asyncio.run(_persist_report(row, high_report, policy_payload))
    high_result = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=policy,
        runs=high_runs,
        findings=high_findings,
        auto_approve_enabled=True,
    )
    assert high_result.kind is RouteKind.AUTO_REJECT
    assert "deterministic_finding_reject" in high_result.reason_codes
    assert high_result.risk_level == "high"


def test_mixed_framework_and_plugin_medium_findings_still_manual_review() -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    report = _clean_report_with_extensions(
        row,
        osv_findings=[
            {"severity": "medium", "rule_id": "GHSA-fw-mix", "dependency_origin": "framework"},
            {"severity": "medium", "rule_id": "GHSA-pg-mix", "dependency_origin": "plugin"},
        ],
    )
    _, runs, findings = asyncio.run(_persist_report(row, report, policy_payload))
    result = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        runs=runs,
        findings=findings,
        auto_approve_enabled=True,
    )
    assert result.kind is RouteKind.MANUAL_REVIEW
    assert result.coverage["finding_summary"]["framework_baseline_count"] == 1
    assert result.coverage["finding_summary"]["manual_count"] == 1


# ==============================================================================
# 审查回归：P0-01 / P1-01 / P1-02 / P1-03 / P1-04 / P2-01 ~ P2-05
# ==============================================================================


def _osv_target_model(row: Mapping[str, Any]) -> Any:
    wire = ReviewRequest.model_validate_json(bytes(row["request_body"]))
    report = _clean_report_with_extensions(row)
    for check in report.checks or ():
        if check.id is CheckId.OSV_DEPENDENCY:
            return check.target
    raise AssertionError(f"no osv check target for {wire.request_id}")


def test_p0_01_osv_fingerprint_inputs_and_unlabeled_origin_identity() -> None:
    policy_payload = _policy_payload()
    row = _request_row(policy_payload)
    target = _osv_target_model(row)
    target_dump = target.model_dump(mode="json")

    def fp(**overrides: Any) -> str:
        data: dict[str, Any] = {
            "check_id": "osv_dependency",
            "rule_id": "GHSA-fp-subject",
            "severity": "high",
            "category": "dependency",
            "message": "same message",
            "suggestion": "",
            "deterministic": True,
            "target": target_dump,
            "advisory_id": "GHSA-fp-subject",
            "package_name": "requests",
            "package_version": "2.31.0",
            "path": "main.py",
            "line_start": 7,
            "line_end": 7,
        }
        data.update(overrides)
        materialized = _materialize_finding(
            finding=ReportFinding.model_validate(data),
            artifact_id=ARTIFACT_ID,
            run={"id": "run-osv-fp"},
            files_by_path={"main.py": {"id": "file_main", "sha256": FILE_SHA}},
            egress_events_by_id={},
            verification_issues=[],
        )
        return str(materialized["fingerprint"])

    baseline = fp()
    # dependency_origin or "plugin" 归一：未标注与显式 plugin 同指纹，framework 绝不与二者碰撞。
    assert fp(dependency_origin="plugin") == baseline
    assert fp(dependency_origin=None) != fp(dependency_origin="framework")
    assert fp(dependency_origin="framework") != baseline

    assert (
        fp(target=target.model_copy(update={"name": "runtime:target-2"}).model_dump(mode="json"))
        != baseline
    )
    assert fp(package_name="urllib3") != baseline
    assert fp(package_version="2.32.0") != baseline
    assert fp(advisory_id="GHSA-other-0001") != baseline
    assert fp(check_id="osv_dependency", rule_id="GHSA-other-rule") != baseline


@pytest.mark.parametrize("order", ["fw_first", "pg_first"])
def test_p0_01_same_fingerprint_merge_keeps_non_framework_in_both_orders(
    monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    from app.artifacts import external_review_evidence as evidence_module

    original = evidence_module._materialize_finding

    def forced_fp(*, finding: Any, **kwargs: Any) -> dict[str, Any]:
        result = original(finding=finding, **kwargs)
        if finding.check_id is CheckId.OSV_DEPENDENCY:
            result["fingerprint"] = "forced-same-fingerprint"
        return result

    monkeypatch.setattr(evidence_module, "_materialize_finding", forced_fp)
    policy_payload = _policy_payload()
    row = _request_row(policy_payload)
    fw_item = {
        "severity": "low",
        "rule_id": "GHSA-shared-merge",
        "dependency_origin": "framework",
    }
    pg_item = {
        "severity": "medium",
        "rule_id": "GHSA-shared-merge",
        "dependency_origin": "plugin",
    }
    for items in ([fw_item, pg_item] if order == "fw_first" else [pg_item, fw_item],):
        report = _clean_report_with_extensions(row, include_pyright=False, osv_findings=items)
        evidence = _materialize(row, report, policy_payload)
        merged = [f for f in evidence.findings if f["rule_id"] == "GHSA-shared-merge"]
        assert len(merged) == 1
        assert merged[0]["severity"] == "medium"
        assert merged[0]["metadata"].get("origin") == "plugin"
        assert not merged[0]["metadata"].get("framework_baseline")

    # 未标注来源同样属于非框架发现，也压过 framework。
    unlabeled_item = {
        "severity": "medium",
        "rule_id": "GHSA-shared-merge",
        "dependency_origin": None,
    }
    report = _clean_report_with_extensions(
        row, include_pyright=False, osv_findings=[fw_item, unlabeled_item]
    )
    evidence = _materialize(row, report, policy_payload)
    merged = [f for f in evidence.findings if f["rule_id"] == "GHSA-shared-merge"]
    assert len(merged) == 1
    assert merged[0]["severity"] == "medium"
    assert merged[0]["metadata"].get("origin") != "framework"


def _failed_report_with_osv(
    row: Mapping[str, Any],
    *,
    osv_findings: list[dict[str, Any]],
    osv_counts: dict[str, int],
) -> ReviewReport:
    base = _clean_report_with_extensions(
        row, include_pyright=False, osv_findings=osv_findings, osv_counts=osv_counts
    )
    data = base.model_dump(mode="json")
    data["status"] = "failed"
    data["error_code"] = "upstream_timeout"
    data["recommendation"] = "manual_review"
    data["summary"] = "upstream timeout during external review"
    for check in data["checks"]:
        if check["id"] == "static_ast_graph":
            check["status"] = "failed"
            check["reason"] = "upstream_timeout"
            break
    from pydantic import TypeAdapter

    from app.artifacts.external_review_contract import CheckResult

    parsed_checks = [TypeAdapter(CheckResult).validate_python(item) for item in data["checks"]]
    data["coverage"] = _build_coverage(_required_checks(base), parsed_checks).model_dump(
        mode="json"
    )
    return ReviewReport.model_validate(data)


def test_p1_01_framework_high_finding_allows_retry_while_plugin_blocks_retry() -> None:
    policy_payload = _policy_payload()
    row = _request_row(policy_payload)

    fw_report = _failed_report_with_osv(
        row,
        osv_findings=[
            {"severity": "high", "rule_id": "GHSA-fw-retry-high", "dependency_origin": "framework"}
        ],
        osv_counts={
            "vulnerability_count": 1,
            "framework_vulnerability_count": 1,
            "plugin_vulnerability_count": 0,
        },
    )
    fw_evidence = _materialize(row, fw_report, policy_payload)
    assert fw_evidence.has_deterministic_blocker is False
    assert fw_evidence.retryable_failure is True

    pg_report = _failed_report_with_osv(
        row,
        osv_findings=[
            {"severity": "high", "rule_id": "GHSA-pg-retry-high", "dependency_origin": "plugin"}
        ],
        osv_counts={
            "vulnerability_count": 1,
            "framework_vulnerability_count": 0,
            "plugin_vulnerability_count": 1,
        },
    )
    pg_evidence = _materialize(row, pg_report, policy_payload)
    assert pg_evidence.has_deterministic_blocker is True
    assert pg_evidence.retryable_failure is False

    retry_row = {
        **row,
        "request_state": "active",
        "attempt": 1,
        "deadline_at": NOW + timedelta(hours=2),
        "target_snapshot": {**dict(row["target_snapshot"]), "max_attempts": 3},
    }
    retry_now = NOW + timedelta(minutes=10)
    retry_request = build_retry_request(retry_row, fw_evidence, retry_now)
    assert retry_request is not None
    assert retry_request["attempt"] == 2
    assert build_retry_request(retry_row, pg_evidence, retry_now) is None


def test_p1_01_framework_high_finding_allows_optional_ocr_skip() -> None:
    from test_artifact_routing import POLICY_ID as routing_policy_id
    from test_artifact_routing import _artifact as _routing_artifact
    from test_artifact_routing import _finding, _policy, _runs

    policy = _policy(
        auto_approve=True,
        required_stages=["static", "archive_verify", "runtime", "triage_small_llm"],
        ocr_mode="optional",
        min_skip_confidence=0.95,
    )
    runs = [
        *_runs(),
        {
            "id": "run-archive",
            "type": "archive_verify",
            "status": "succeeded",
            "policy_version_id": routing_policy_id,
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
            "policy_version_id": routing_policy_id,
            "coverage": {
                "outcome": "completed",
                "stage_name": "triage_small_llm",
                "complete": True,
                "confidence": 0.99,
                "suspicious": False,
            },
            "raw_result": {"confidence": 0.99, "suspicious": False},
        },
        {
            "id": "run-ocr",
            "type": "ocr_deep_review",
            "status": "cancelled",
            "policy_version_id": routing_policy_id,
            "coverage": {
                "outcome": "skipped",
                "stage_name": "ocr_deep_review",
                "complete": False,
            },
        },
        {
            "id": "run-dep-extra",
            "type": "dependency",
            "status": "succeeded",
            "policy_version_id": routing_policy_id,
            "coverage": {"outcome": "completed", "stage_name": "dependency", "complete": True},
        },
    ]
    fw_finding = _finding(
        severity="high",
        deterministic=True,
        source="dependency",
        fingerprint="fw-ocr-skip-high",
        run_id="run-dep-extra",
    )
    fw_finding["metadata"] = {"origin": "framework", "framework_baseline": True}
    result = RoutingEvaluator().evaluate(
        artifact=_routing_artifact(),
        policy=policy,
        runs=runs,
        findings=[fw_finding],
        auto_approve_enabled=True,
    )
    assert result.kind is RouteKind.AUTO_APPROVE
    assert result.coverage["finding_summary"]["framework_baseline_count"] == 1
    assert result.coverage["finding_summary"]["manual_count"] == 0


def test_p1_02_readiness_and_runtime_bind_to_target_reviewer_only() -> None:
    now = datetime.now(UTC)
    row_a_missing = _instance_row(
        _heartbeat(
            reviewer_id="rev-target-a",
            instance_id="inst-a",
            tool_versions={"reviewer": "1", "static": "1", "yara": "4.5"},
            component_data_updated_at={"yara_offline": now - timedelta(minutes=5)},
            ruleset_updated_at=now - timedelta(minutes=5),
            sampled_at=now,
        )
    )
    row_b_full = _instance_row(
        _heartbeat(
            reviewer_id="rev-target-b",
            instance_id="inst-b",
            tool_versions={"reviewer": "1", "static": "1", "yara": "4.5", "osv": "0.9"},
            component_data_updated_at={
                "yara_offline": now - timedelta(minutes=5),
                "osv_dependency": now - timedelta(minutes=5),
            },
            ruleset_updated_at=now - timedelta(minutes=5),
            sampled_at=now,
        )
    )
    policy = _readiness_policy()
    repo = _StaticHeartbeatRepo([row_a_missing, row_b_full])

    issues_a = asyncio.run(
        check_external_reviewer_readiness(repo, policy, reviewer_id="rev-target-a", now=now)
    )
    assert [item["code"] for item in issues_a] == ["osv_dependency_missing"]
    assert (
        asyncio.run(
            check_external_reviewer_readiness(repo, policy, reviewer_id="rev-target-b", now=now)
        )
        == []
    )

    # A 组件齐全但 osv 过期，同样不得借用 B 的新鲜时间戳通过。
    row_a_stale_osv = _instance_row(
        _heartbeat(
            reviewer_id="rev-target-a",
            instance_id="inst-a",
            tool_versions={"reviewer": "1", "static": "1", "yara": "4.5", "osv": "0.9"},
            component_data_updated_at={
                "yara_offline": now - timedelta(minutes=5),
                "osv_dependency": now - timedelta(hours=30),
            },
            ruleset_updated_at=now - timedelta(minutes=5),
            sampled_at=now,
        )
    )
    stale_repo = _StaticHeartbeatRepo([row_a_stale_osv, row_b_full])
    stale_codes = [
        item["code"]
        for item in asyncio.run(
            check_external_reviewer_readiness(
                stale_repo, policy, reviewer_id="rev-target-a", now=now
            )
        )
    ]
    assert stale_codes == ["osv_dependency_data_stale"]

    settings = _external_runtime_settings()
    cfg = replace(
        settings.artifacts,
        external_review=replace(
            settings.artifacts.external_review,
            reviewer_id="rev-target-a",
            runtime_image_digest="",
        ),
        review=replace(settings.artifacts.review, enabled=True),
    )
    runtime = ArtifactRuntime(
        config=cfg,
        settings=settings,
        database_url="",
        store=None,
        repository=stale_repo,
        clock=lambda: now,
    )
    runtime_issues = asyncio.run(runtime.review_policy_readiness_issues(policy))
    assert [item["code"] for item in runtime_issues] == ["osv_dependency_data_stale"]


@pytest.mark.parametrize(
    ("osv_findings", "osv_counts"),
    [
        (
            [
                {
                    "severity": "medium",
                    "rule_id": "GHSA-mismatch-fw-only",
                    "dependency_origin": "framework",
                }
            ],
            {
                "vulnerability_count": 1,
                "framework_vulnerability_count": 0,
                "plugin_vulnerability_count": 1,
            },
        ),
        (
            [],
            {
                "vulnerability_count": 2,
            },
        ),
    ],
)
def test_p1_03_materialized_osv_count_mismatch_degrades_run_and_blocks_auto_approve(
    osv_findings: list[dict[str, Any]], osv_counts: dict[str, int]
) -> None:
    policy_payload = _policy_payload()
    row = _request_row(policy_payload)
    report = _clean_report_with_extensions(
        row,
        include_pyright=False,
        osv_findings=osv_findings,
        osv_counts=osv_counts,
        omit_osv_attribution="plugin_vulnerability_count" not in osv_counts,
    )
    evidence = _materialize(row, report, policy_payload)
    assert any(
        "osv_vulnerability_count_mismatch" in issue for issue in evidence.verification_issues
    )

    dep_runs = [r for r in evidence.runs if r["type"] == "dependency"]
    mismatched = [r for r in dep_runs if r["error_code"] == "osv_vulnerability_count_mismatch"]
    assert mismatched
    for run in mismatched:
        assert run["status"] == "failed"
        assert run["coverage"]["outcome"] == "degraded"
        assert run["coverage"]["complete"] is False

    # 对物化结果评估真实路由：依赖运行失败/降级绝不能自动批准。
    runs = list(evidence.runs)
    findings = list(evidence.findings)
    result = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        runs=runs,
        findings=findings,
        auto_approve_enabled=True,
    )
    assert result.kind is not RouteKind.AUTO_APPROVE


def test_p1_03_osv_evidence_cross_field_count_rules() -> None:
    from app.artifacts.external_review_contract import OsvDependencyEvidence

    OsvDependencyEvidence.model_validate(
        {
            "vulnerability_count": 3,
            "framework_vulnerability_count": 1,
            "plugin_vulnerability_count": 2,
            "package_count": 10,
            "framework_package_count": 4,
            "plugin_package_count": 5,
        }
    )
    with pytest.raises(ValidationError):
        OsvDependencyEvidence.model_validate(
            {
                "package_count": 10,
                "framework_package_count": 6,
                "plugin_package_count": 5,
            }
        )
    with pytest.raises(ValidationError):
        OsvDependencyEvidence.model_validate(
            {
                "vulnerability_count": 3,
                "framework_vulnerability_count": 1,
                "plugin_vulnerability_count": 1,
            }
        )


def test_p1_04_peer_default_heartbeat_satisfies_e2e_auto_approve_policy() -> None:
    from test_external_review_e2e_queue_routing import _auto_approve_policy_payload

    key_pair = generate_test_keypair("rev-k1")
    peer = LocalExternalReviewPeer(
        market_public_keys={},
        reviewer_keys={"rev-k1": key_pair},
        reviewer_id="rev-default-hb",
        market_base_url="http://127.0.0.1:9",
    )
    captured: dict[str, bytes] = {}

    async def fake_send(
        method: str,
        path: str,
        body: bytes = b"",
        *,
        key_id: str | None = None,
        sender: str | None = None,
        timestamp_override: int | str | datetime | None = None,
        nonce_override: str | None = None,
        idempotency_key: str | None = None,
        extra_query: str = "",
    ) -> httpx.Response:
        captured["body"] = body
        return httpx.Response(200, json={"applied": True})

    peer.send_signed_raw = fake_send
    now = datetime.now(UTC)
    response = asyncio.run(
        peer.send_heartbeat(
            ready=True,
            sampled_at=now,
            ruleset_updated_at=now,
        )
    )
    assert response.status_code == 200
    hb = ReviewerHeartbeat.model_validate_json(captured["body"])
    worker_payload = heartbeat_to_worker_payload(hb, ttl_seconds=60)
    assert "pyright_typecheck" in worker_payload["components"]
    assert "egress_observation" in worker_payload["components"]
    row = {**worker_payload, "live": True}
    policy = parse_review_policy(_auto_approve_policy_payload())
    issues = asyncio.run(
        check_external_reviewer_readiness(
            _StaticHeartbeatRepo([row]), policy, reviewer_id=hb.reviewer_id
        )
    )
    assert issues == []


def test_p2_01_public_review_finding_whitelist_and_schema_forbid() -> None:
    raw = {
        "id": "finding-w1",
        "artifact_id": ARTIFACT_ID,
        "run_id": "run-w1",
        "fingerprint": "fp-w1",
        "rule_id": "GHSA-w1",
        "file_path": "requirements.txt",
        "severity": "medium",
        "message": "vulnerable package",
        "status": "open",
        "source": "dependency",
        "deterministic": True,
        "created_at": NOW,
        "correlation": {"stable_artifact_id": "art-old", "dependency": {"p": "x"}},
        "metadata": {
            "check_id": "osv_dependency",
            "origin": "framework",
            "framework_baseline": True,
            "advisory_side_check": False,
            "external_review": True,
            "dependency": {"internal": True},
            "secret": "sk-should-never-leak-01234567890123456789",
        },
    }
    projected = public_review_finding(raw)
    assert "correlation" not in projected
    assert set(projected["metadata"]) <= {
        "check_id",
        "origin",
        "framework_baseline",
        "advisory_side_check",
    }
    assert projected["metadata"]["origin"] == "framework"
    assert projected["metadata"]["framework_baseline"] is True
    assert projected["advisory"] is False
    validated = PublicReviewFinding.model_validate(projected)
    dumped = validated.model_dump(mode="json")
    assert "correlation" not in dumped
    assert dumped["metadata"]["origin"] == "framework"
    assert dumped["metadata"]["framework_baseline"] is True

    with pytest.raises(ValidationError):
        PublicReviewFinding.model_validate(
            {**projected, "metadata": {**projected["metadata"], "extra_internal": "x"}}
        )
    with pytest.raises(ValidationError):
        PublicReviewFinding.model_validate(
            {**projected, "metadata": {**projected["metadata"], "origin": "third_party"}}
        )


def test_p2_02_health_component_missing_and_independent_timestamp_no_fallback() -> None:
    base = _instance_row(
        _heartbeat(
            reviewer_id="rev-health-a",
            tool_versions={"reviewer": "1.2", "yara": "4.5", "osv": "0.9"},
            ruleset_updated_at=NOW - timedelta(minutes=10),
        )
    )
    # 模拟只有 reviewer 顶层 ready 与时间戳、缺组件行的数据：绝不回退 reviewer 组件。
    reviewer_only = {
        **base,
        "components": {
            "reviewer": {
                "ready": True,
                "reason": "",
                "version": "1.2",
                "data_updated_at": _iso(NOW - timedelta(minutes=2)),
            }
        },
    }
    health_a = _resolved_tool_health(
        _readiness_policy(),
        [reviewer_only],
        [
            {
                "type": "dependency",
                "completed_at": NOW.isoformat(),
                "coverage": {"advisory_generated_at": _iso(NOW - timedelta(minutes=1))},
            }
        ],
        heartbeat_error=False,
        require_freshness=True,
        reviewer_id="rev-health-a",
        now=NOW,
    )
    assert health_a["osv_dependency"]["ready"] is False
    assert health_a["yara_offline"]["ready"] is False

    # 声明了独立组件时间戳但该组件缺失/过期时，更晚的历史 review_runs 不得把它刷成新鲜。
    missing_osv_independent = _instance_row(
        _heartbeat(
            reviewer_id="rev-health-a",
            tool_versions={"reviewer": "1.2", "yara": "4.5"},
            component_data_updated_at={"yara_offline": NOW - timedelta(minutes=5)},
            ruleset_updated_at=NOW - timedelta(minutes=10),
        )
    )
    latest_runs = [
        {
            "type": "dependency",
            "completed_at": NOW.isoformat(),
            "coverage": {"advisory_generated_at": _iso(NOW - timedelta(minutes=1))},
        }
    ]
    policy = _readiness_policy()
    health_ind = _resolved_tool_health(
        policy,
        [missing_osv_independent],
        latest_runs,
        heartbeat_error=False,
        require_freshness=True,
        reviewer_id="rev-health-a",
        now=NOW,
    )
    assert health_ind["osv_dependency"]["ready"] is False

    stale_independent_row = _instance_row(
        _heartbeat(
            reviewer_id="rev-health-a",
            tool_versions={"reviewer": "1.2", "yara": "4.5", "osv": "0.9"},
            component_data_updated_at={
                "yara_offline": NOW - timedelta(minutes=5),
                "osv_dependency": NOW - timedelta(hours=30),
            },
            ruleset_updated_at=NOW - timedelta(minutes=10),
        )
    )
    health_stale = _resolved_tool_health(
        policy,
        [stale_independent_row],
        latest_runs,
        heartbeat_error=False,
        require_freshness=True,
        reviewer_id="rev-health-a",
        now=NOW,
    )
    assert health_stale["osv_dependency"]["ready"] is False
    assert health_stale["osv_dependency"]["reason"] == "osv_dependency_data_stale"


def test_p2_03_review_operations_pyright_projection_is_non_gating() -> None:
    base_cfg = load_settings({}).artifacts
    cfg = replace(
        base_cfg,
        review=replace(base_cfg.review, enabled=True, auto_approve_enabled=True),
        external_review=replace(base_cfg.external_review, reviewer_id="rev-health-a"),
    )
    policy_payload = _policy_payload()
    policy_model = parse_review_policy(policy_payload)
    sha = review_policy_sha256(policy_model)
    active = {
        "id": POLICY_ID,
        "version": "v1",
        "policy": policy_model.model_dump(mode="json"),
        "policy_sha256": sha,
        "validation_summary": {"valid": True, "policy_sha256": sha},
    }
    fresh = NOW - timedelta(minutes=5)

    def _row_with_components(pyright_ready: bool | None) -> dict[str, Any]:
        comps: dict[str, Any] = {
            "reviewer": {
                "ready": True,
                "reason": "",
                "version": "1.2",
                "data_updated_at": _iso(fresh),
            },
        }
        for name in (
            "runtime",
            "archive_verify",
            "static_ast_graph",
            "osv_dependency",
            "triage_small_llm",
        ):
            comps[name] = {
                "ready": True,
                "reason": "",
                "version": "1.0",
                "data_updated_at": _iso(fresh),
            }
        if pyright_ready is not None:
            comps["pyright_typecheck"] = {
                "ready": pyright_ready,
                "reason": "" if pyright_ready else "pyright_failed",
                "version": "1.1.410",
                "data_updated_at": _iso(fresh),
            }
        return {
            "worker_kind": "external_reviewer",
            "worker_id": "rev-health-a",
            "instance_id": "inst-a",
            "live": True,
            "observed_at": NOW.isoformat(),
            "ruleset_updated_at": _iso(fresh),
            "components": comps,
        }

    class _OpsRepo:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        async def list_review_worker_heartbeats(self, limit: int = 100) -> list[dict[str, Any]]:
            return self._rows

        async def list_latest_review_tool_runs(self) -> list[dict[str, Any]]:
            return []

        async def get_active_review_policy(self) -> dict[str, Any]:
            return active

        async def get_review_observability_snapshot(self, since: datetime) -> dict[str, Any]:
            return {
                "window_started_at": since,
                "queue": [],
                "stages": [],
                "manual_wait": {},
                "routing": [],
                "revoke": [],
            }

    for pyright_state in (False, None):
        runtime = ArtifactRuntime(
            config=cfg,
            settings=_external_runtime_settings(auto_approve_enabled=True),
            database_url="",
            store=None,
            repository=_OpsRepo([_row_with_components(pyright_state)]),
            clock=lambda: NOW,
        )
        status = asyncio.run(runtime.review_operations_status())
        model = ReviewOperationsResponse.model_validate(status)
        assert status["health"]["review"]["ready"] is True
        assert status["health"]["review"]["auto_approve_effective"] is True
        assert model.health.review.ready is True
        assert model.health.review.auto_approve_effective is True
        py_tools = [t for t in model.health.tools if t.name == "pyright_typecheck"]
        assert len(py_tools) == 1
        assert py_tools[0].enabled is True
        assert py_tools[0].ready is False
        assert len(model.health.tools) <= 15


def test_p2_04_and_p2_05_pyright_degradation_scope_and_config_warning_redaction() -> None:
    policy_payload = _policy_payload()
    row = _request_row(policy_payload)
    report = _clean_report_with_extensions(row, pyright_status="degraded")
    raw = report.model_dump(mode="json")
    for check in raw["checks"]:
        if check["id"] == "osv_dependency":
            check["status"] = "degraded"
            check["reason"] = "osv_data_stale"
            break
    from pydantic import TypeAdapter

    from app.artifacts.external_review_contract import CheckResult

    parsed_checks = [TypeAdapter(CheckResult).validate_python(item) for item in raw["checks"]]
    raw["status"] = "degraded"
    raw["error_code"] = "osv_data_stale"
    raw["coverage"] = _build_coverage(_required_checks(report), parsed_checks).model_dump(
        mode="json"
    )
    degraded_report = ReviewReport.model_validate(raw)

    status = project_external_review_status(
        [
            {
                "request_id": "xrv-proj-1",
                "attempt": 1,
                "reviewer_id": "rev-1",
                "policy_version_id": POLICY_ID,
                "phase": "completed",
                "request_state": "terminal",
                "created_at": NOW.isoformat(),
                "finished_at": NOW.isoformat(),
                "target_snapshot": {},
                "terminal_status": "degraded",
                "terminal_reason": "osv_data_stale",
            }
        ],
        policy=parse_review_policy(policy_payload),
        latest_report_payload=degraded_report.model_dump(mode="json"),
    )
    assert status is not None
    PublicExternalReviewStatus.model_validate(status)
    assert "pyright_degraded" not in status["degradation_reasons"]
    assert "osv_data_stale" in status["degradation_reasons"]

    secret_items = [
        "token=supersecretvalue1234567890",
        "api failed with ghp_1234567890123456789012345678 in header",
        "postgres://user:passw0rd@db.internal:5432/app?secret=topsecretvalue",
    ]
    clean = _clean_report_with_extensions(row, pyright_status="degraded")
    clean_data = clean.model_dump(mode="json")
    for check in clean_data["checks"]:
        if check["id"] == "pyright_typecheck":
            check["evidence"]["config_warnings"] = secret_items
            check["reason"] = "pyright_degraded"
            break
    py_report = ReviewReport.model_validate(clean_data)
    evidence = _materialize(row, py_report, policy_payload)
    py_runs = [r for r in evidence.runs if r["type"] == "pyright_typecheck"]
    assert len(py_runs) == 1
    expected_warnings = [redact_llm_text(item, maximum=256) for item in secret_items]
    assert py_runs[0]["coverage"]["config_warnings"] == expected_warnings
    assert py_runs[0]["raw_result"]["config_warnings"] == expected_warnings
    joined = " ".join(py_runs[0]["coverage"]["config_warnings"])
    for secret in (
        "supersecretvalue1234567890",
        "ghp_1234567890123456789012345678",
        "passw0rd",
        "topsecretvalue",
    ):
        assert secret not in joined
    # pyright 自身的 run 保留降级原因，只是不进入整轮 degradation_reasons。
    assert py_runs[0]["coverage"]["error_code"] == "pyright_degraded"


def test_p2_06_memory_correlation_preserves_admin_keys_replaces_evidence() -> None:
    repo = InMemoryArtifactRepository()
    artifact = {**_artifact(), "review_status": "scanning"}
    repo.artifacts[ARTIFACT_ID] = artifact
    now_dt = datetime.now(UTC)

    def evidence(run_id: str, correlation: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(
            runs=[
                {
                    "id": run_id,
                    "type": "dependency",
                    "status": "succeeded",
                    "coverage": {},
                    "raw_result": {},
                }
            ],
            findings=[
                {
                    "run_id": run_id,
                    "fingerprint": "fp-corr-mem",
                    "rule_id": "GHSA-corr",
                    "severity": "high",
                    "category": "dependency",
                    "message": "correlation case",
                    "source": "dependency",
                    "deterministic": True,
                    "metadata": {},
                    "correlation": correlation,
                }
            ],
            suggested_category="",
        )

    repo._memory_persist_external_evidence(
        artifact=artifact,
        policy_version_id=POLICY_ID,
        evidence=evidence(
            "run-mem-1",
            {
                "admin_note": "initial",
                "stable_artifact_id": "art-base",
                "verification": {"round": 1},
                "egress": {"round": 1},
                "dependency": {"origin": "plugin", "round": 1},
            },
        ),
        now_dt=now_dt,
    )
    # 管理员在两次物化之间修改非证据关联键。
    for values in repo.findings.values():
        for item in values:
            if item["fingerprint"] == "fp-corr-mem":
                item["correlation"]["admin_note"] = "edited-by-admin"
                item["correlation"]["owner_review_note"] = "keep"
    repo._memory_persist_external_evidence(
        artifact=artifact,
        policy_version_id=POLICY_ID,
        evidence=evidence(
            "run-mem-2",
            {
                "admin_note": "reviewer-must-not-overwrite",
                "reviewer_only_key": "drop",
                "verification": {"round": 2},
                "dependency": {"origin": "framework", "round": 2},
            },
        ),
        now_dt=now_dt + timedelta(minutes=1),
    )
    stored = [
        item
        for values in repo.findings.values()
        for item in values
        if item["fingerprint"] == "fp-corr-mem"
    ]
    assert len(stored) == 1
    assert stored[0]["correlation"] == {
        "admin_note": "edited-by-admin",
        "owner_review_note": "keep",
        "stable_artifact_id": "art-base",
        "verification": {"round": 2},
        "dependency": {"origin": "framework", "round": 2},
    }


def test_p2_r06_config_warnings_redacts_quoted_keys_and_internal_paths() -> None:
    warnings = [
        '{"api_key": "quotedJsonKey9f8e7d6c5b"}',
        "'token': 'singleQuotedTok1a2b3c4d'",
        'password = "pwAssigned5e6f7g8h"',
        "client_secret = 'csVal9876543210'",
        'password = "示例\'剩余内容"',
        'password = "abc\'def"',
        "'token': 'x\"y'",
        "load failed at /etc/astrbot/secrets.yaml",
        "read /root/.ssh/config and /home/dev/.env",
        "paths /opt/astrbot/pyproject.toml /var/lib/astrbot/cache",
        "/tmp/reviewer/work/config.json",
        "/srv/reviewer/config.yaml",
        "/workspace/plugin/pyproject.toml",
        "config:/etc/reviewer/config.yaml",
        r"win path C:\Users\Admin\secrets.ini",
        "file:///tmp/reviewer/work/config.json",
        "file:///workspace/plugin/pyproject.toml",
        r'"C:\Program Files\Reviewer\config.json"',
        '"/tmp/reviewer work/config.json"',
        "'file:///tmp/reviewer/work dir/config.json'",
        '"file:///workspace/plugin dir/pyproject.toml"',
        r'"C:/Program Files/Reviewer/config.json"',
        "file:///tmp/reviewer,backup/config.json",
        "file:///workspace/plugin;backup/pyproject.toml",
    ]
    forbidden = (
        "quotedJsonKey9f8e7d6c5b",
        "singleQuotedTok1a2b3c4d",
        "pwAssigned5e6f7g8h",
        "csVal9876543210",
        "剩余内容",
        "abc'def",
        'x"y',
        "/etc/",
        "/root/",
        "/home/",
        "/opt/",
        "/var/",
        "/tmp/",
        "/srv/",
        "/workspace/",
        "secrets.yaml",
        "secrets.ini",
        "config.json",
        "reviewer/config.yaml",
        "plugin/pyproject.toml",
        "pyproject.toml",
        "C:\\",
        "file://",
        "Program Files",
        "reviewer work",
        "C:/",
        "reviewer,backup",
        "plugin;backup",
    )
    for item in warnings:
        cleaned = redact_llm_text(item, maximum=256)
        assert "[REDACTED]" in cleaned, (item, cleaned)
        assert not any(bad in cleaned for bad in forbidden), (item, cleaned)

    for exact_sample in (
        "file:///tmp/reviewer/work/config.json",
        "file:///workspace/plugin/pyproject.toml",
        r'"C:\Program Files\Reviewer\config.json"',
        '"/tmp/reviewer work/config.json"',
        r'"C:/Program Files/Reviewer/config.json"',
        "file:///tmp/reviewer,backup/config.json",
        "file:///workspace/plugin;backup/pyproject.toml",
    ):
        assert redact_llm_text(exact_sample, maximum=256) == "[REDACTED]"
    assert redact_llm_text("config:/etc/reviewer/config.yaml", maximum=256) == ("config:[REDACTED]")
    cleaned_comma = redact_llm_text(
        "open file:///tmp/reviewer,backup/config.json, next", maximum=256
    )
    assert cleaned_comma == "open [REDACTED], next"
    cleaned_semicolon = redact_llm_text(
        "open file:///workspace/plugin;backup/pyproject.toml; next", maximum=256
    )
    assert cleaned_semicolon == "open [REDACTED]; next"
    assert redact_llm_text("open C:/Reviewer/config.json", maximum=256) == "open [REDACTED]"
    for root in (
        "/tmp/",
        "/srv/",
        "/workspace/",
        "/etc/",
        "/root/",
        "/opt/",
        "/var/",
        "/home/",
        "/usr/",
        "/proc/",
        "/run/",
        "/app/",
    ):
        cleaned_root = redact_llm_text(f"open {root}nested/secretfile.cfg", maximum=256)
        assert root not in cleaned_root
        assert "secretfile.cfg" not in cleaned_root
        assert "[REDACTED]" in cleaned_root

    url_text = "docs https://example.com/etc/guide and https://example.com/tmp/page"
    cleaned_url = redact_llm_text(url_text, maximum=256)
    assert "https://example.com/etc/guide" in cleaned_url
    assert "https://example.com/tmp/page" in cleaned_url

    policy_payload = _policy_payload()
    row = _request_row(policy_payload)
    report = _clean_report_with_extensions(row, pyright_status="degraded")
    data = report.model_dump(mode="json")
    for check in data["checks"]:
        if check["id"] == "pyright_typecheck":
            check["evidence"]["config_warnings"] = warnings
            break
    parsed = ReviewReport.model_validate(data)
    evidence = _materialize(row, parsed, policy_payload)
    py_runs = [r for r in evidence.runs if r["type"] == "pyright_typecheck"]
    assert len(py_runs) == 1
    for container in ("coverage", "raw_result"):
        redacted_items = py_runs[0][container]["config_warnings"]
        assert len(redacted_items) == len(warnings)
        for item in redacted_items:
            assert "[REDACTED]" in item
            assert not any(bad in item for bad in forbidden)
    public_items = public_review_run(py_runs[0])["coverage"]["config_warnings"]
    assert all("[REDACTED]" in item for item in public_items)
    assert all(not any(bad in item for bad in forbidden) for item in public_items)


def test_p2_r06_unquoted_windows_paths_with_spaces_redaction() -> None:
    warnings = [
        r"could not load C:\Users\Jane Smith\pyrightconfig.json",
        r"open C:\Users\Jane Smith\sub dir\pyrightconfig.json and retry",
        r"load C:/Users/Jane Smith/pyrightconfig.json",
        r"load C:/Program Files/Reviewer/pyrightconfig.json failed",
        r"open C:\Program Files\Reviewer\pyrightconfig.json",
    ]
    forbidden = (
        "Jane",
        "Smith",
        "Program Files",
        "sub dir",
        "pyrightconfig.json",
        "C:\\",
        "C:/",
    )
    for item in warnings:
        cleaned = redact_llm_text(item, maximum=256)
        assert "[REDACTED]" in cleaned, (item, cleaned)
        assert not any(secret in cleaned for secret in forbidden), (item, cleaned)

    assert (
        redact_llm_text(r"could not load C:\Users\Jane Smith\pyrightconfig.json", maximum=256)
        == "could not load [REDACTED]"
    )
    assert (
        redact_llm_text(
            r"could not load C:\Users\Jane Smith\pyrightconfig.json and retry", maximum=256
        )
        == "could not load [REDACTED] and retry"
    )
    assert (
        redact_llm_text(r"load C:/Users/Jane Smith/pyrightconfig.json failed", maximum=256)
        == "load [REDACTED] failed"
    )
    assert (
        redact_llm_text(r"could not load C:\Users\Jane Smith\pyrightconfig.json, next", maximum=256)
        == "could not load [REDACTED], next"
    )
    assert (
        redact_llm_text(
            r"could not load C:\Users\Jane Smith\pyrightconfig.json and yes/no", maximum=256
        )
        == "could not load [REDACTED] and yes/no"
    )
    assert (
        redact_llm_text(r"compare C:\Users\Jane Smith\a.py and /etc/passwd", maximum=256)
        == "compare [REDACTED] and [REDACTED]"
    )

    for sentence in (
        "could not load the config file and retry",
        "drive C: is full, check ratio a:b and either/or",
        "failed to read settings from disk, please retry",
    ):
        assert redact_llm_text(sentence, maximum=256) == sentence

    policy_payload = _policy_payload()
    row = _request_row(policy_payload)
    report = _clean_report_with_extensions(row, pyright_status="degraded")
    data = report.model_dump(mode="json")
    for check in data["checks"]:
        if check["id"] == "pyright_typecheck":
            check["evidence"]["config_warnings"] = warnings
            break
    parsed = ReviewReport.model_validate(data)
    evidence = _materialize(row, parsed, policy_payload)
    py_runs = [r for r in evidence.runs if r["type"] == "pyright_typecheck"]
    assert len(py_runs) == 1
    public_items = public_review_run(py_runs[0])["coverage"]["config_warnings"]
    assert public_items == [redact_llm_text(item, maximum=256) for item in warnings]
    assert public_items[0] == "could not load [REDACTED]"
    for item in public_items:
        assert not any(secret in item for secret in forbidden)


@pytest.mark.parametrize("order", ["pyright_first", "static_first"])
def test_p0_r01_pyright_fingerprint_namespace_and_full_route(order: str) -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    base = _clean_report_with_extensions(row, pyright_status="completed")
    data = base.model_dump(mode="json")
    data["findings"] = [
        item for item in data["findings"] if item["check_id"] != "pyright_typecheck"
    ]
    shared_rule = "PY900_SHARED_RULE"
    pyright_finding = {
        "check_id": "pyright_typecheck",
        "rule_id": shared_rule,
        "severity": "info",
        "category": "typecheck",
        "message": "Shared collision message for namespace isolation.",
        "suggestion": "",
        "path": "main.py",
        "line_start": 3,
        "line_end": 3,
        "file_sha256": FILE_SHA,
        "evidence_excerpt": "",
        "deterministic": True,
        "confidence": None,
    }
    static_finding = {
        **copy.deepcopy(pyright_finding),
        "check_id": "static_ast_graph",
        "severity": "critical",
        "category": "dangerous_execution",
        "evidence_excerpt": "confirmed critical static finding",
    }
    ordered = (
        [pyright_finding, static_finding]
        if order == "pyright_first"
        else [static_finding, pyright_finding]
    )
    data["findings"].extend(ordered)
    report = ReviewReport.model_validate(data)

    evidence = _materialize(row, report, policy_payload)
    repeated = _materialize(row, report, policy_payload)
    assert evidence.findings == repeated.findings

    repo, stored_runs, stored_findings = asyncio.run(_persist_report(row, report, policy_payload))
    assert repo.runs
    critical = [
        item
        for item in stored_findings
        if item["rule_id"] == shared_rule and item["severity"] == "critical"
    ]
    side_items = [
        item
        for item in stored_findings
        if item["rule_id"] == shared_rule and item["metadata"].get("advisory_side_check") is True
    ]
    assert len(critical) == 1
    assert len(side_items) == 1
    assert critical[0]["fingerprint"] != side_items[0]["fingerprint"]
    assert critical[0]["deterministic"] is True

    result = RoutingEvaluator().evaluate(
        artifact={**_artifact(), "review_status": "scanning"},
        policy=parse_review_policy(policy_payload),
        runs=stored_runs,
        findings=stored_findings,
        auto_approve_enabled=True,
    )
    assert result.kind is RouteKind.AUTO_REJECT
    assert result.kind.value == "auto_reject"
    assert "deterministic_finding_reject" in result.reason_codes


@pytest.mark.parametrize("order", ["low_first", "high_first"])
def test_p0_r01_same_formal_collision_keeps_higher_risk(order: str) -> None:
    policy_payload = _policy_payload()
    row = _request_row(policy_payload)
    base = _clean_report_with_extensions(row, include_pyright=False)
    data = base.model_dump(mode="json")
    common = {
        "check_id": "static_ast_graph",
        "rule_id": "PY901_DUPLICATE_RULE",
        "category": "dangerous_execution",
        "message": "Duplicate static rule location and message.",
        "suggestion": "",
        "path": "main.py",
        "line_start": 5,
        "line_end": 5,
        "file_sha256": FILE_SHA,
        "evidence_excerpt": "",
        "deterministic": True,
        "confidence": None,
    }
    high_item = {**common, "severity": "high"}
    low_item = {**common, "severity": "low"}
    data["findings"] = [*([low_item, high_item] if order == "low_first" else [high_item, low_item])]
    report = ReviewReport.model_validate(data)
    evidence = _materialize(row, report, policy_payload)
    matched = [item for item in evidence.findings if item["rule_id"] == "PY901_DUPLICATE_RULE"]
    assert len(matched) == 1
    assert matched[0]["severity"] == "high"


def test_p0_r01_merge_guard_protects_formal_from_side_and_framework() -> None:
    from app.artifacts.external_review_evidence import _should_replace_finding

    formal = {
        "deterministic": True,
        "severity": "critical",
        "source": "static",
        "metadata": {},
    }
    side = {
        "deterministic": True,
        "severity": "critical",
        "source": "static",
        "metadata": {"advisory_side_check": True},
    }
    framework = {
        "deterministic": True,
        "severity": "critical",
        "source": "dependency",
        "metadata": {"origin": "framework"},
    }
    for lower in (side, framework):
        assert _should_replace_finding(lower, formal) is True
        assert _should_replace_finding(formal, lower) is False

    non_deterministic_high = {**formal, "deterministic": False, "severity": "high"}
    deterministic_high = {**formal, "severity": "high"}
    assert _should_replace_finding(non_deterministic_high, deterministic_high) is True
    assert _should_replace_finding(deterministic_high, non_deterministic_high) is False


def test_p0_n01_should_replace_prioritizes_severity_and_formal_namespace() -> None:
    from app.artifacts.external_review_evidence import (
        _is_side_or_baseline_finding,
        _should_replace_finding,
    )

    formal = {
        "deterministic": True,
        "severity": "high",
        "source": "runtime",
        "metadata": {"target": {"name": "runtime:4.26.6:python-3.12", "role": "fixed"}},
    }
    shadow_critical = {
        "deterministic": True,
        "severity": "critical",
        "source": "runtime",
        "metadata": {"target": {"name": "runtime:shadow", "role": "shadow"}},
    }
    shadow_stage_key = {
        "deterministic": True,
        "severity": "critical",
        "stage_key": "runtime:shadow",
        "metadata": {},
    }
    for shadow in (shadow_critical, shadow_stage_key):
        assert _is_side_or_baseline_finding(shadow) is True
        assert _is_side_or_baseline_finding(formal) is False
        assert _should_replace_finding(formal, shadow) is False
        assert _should_replace_finding(shadow, formal) is True

    nondet_high = {**formal, "deterministic": False, "severity": "high"}
    det_low = {**formal, "deterministic": True, "severity": "low"}
    assert _should_replace_finding(det_low, nondet_high) is True
    assert _should_replace_finding(nondet_high, det_low) is False


def _run_routing_stage(
    repo: InMemoryArtifactRepository,
    policy_payload: Mapping[str, Any],
    tmp_path: Path,
    *,
    suffix: str,
) -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
    import logging

    from app.artifacts.stages import RoutingStage, StageContext
    from app.artifacts.storage import LocalArtifactStorage

    async def scenario() -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
        policy_model = parse_review_policy(dict(policy_payload))
        repo.policies[POLICY_ID] = {
            "id": POLICY_ID,
            "version": f"policy-{suffix}",
            "schema_version": "1",
            "status": "active",
            "policy": dict(policy_payload),
            "policy_sha256": review_policy_sha256(policy_model),
        }
        repo.artifacts[ARTIFACT_ID]["review_status"] = "scanning"
        current = await repo.get_artifact(ARTIFACT_ID)
        assert current is not None
        context = StageContext.create(
            job={
                "id": f"job-{suffix}",
                "artifact_id": ARTIFACT_ID,
                "type": "route_review",
                "attempts": 1,
                "policy_version_id": POLICY_ID,
                "payload": {},
            },
            artifact=current,
            policy=repo.policies[POLICY_ID],
            repository=repo,
            storage=LocalArtifactStorage(tmp_path, "https://cdn.example.test"),
            tools={},
            logger=logging.getLogger(f"test.{suffix}"),
        )
        outcome = await RoutingStage(auto_approve_enabled=True).execute(context)
        after = await repo.get_artifact(ARTIFACT_ID)
        assert after is not None
        routing_runs = [
            run
            for run in await repo.list_review_runs(ARTIFACT_ID, include_shadow=True)
            if run["type"] == "routing"
        ]
        return outcome, after, routing_runs

    return asyncio.run(scenario())


@pytest.mark.parametrize("order", ["formal_first", "shadow_first"])
def test_p0_n01_runtime_fixed_high_survives_shadow_critical_pipeline(
    tmp_path: Path, order: str
) -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    policy_payload["metadata_runtime"] = {
        "mode": "shadow",
        "astrbot": "4.27.0",
        "python": "3.12",
    }
    shadow_digest = "sha256:" + "b" * 64
    selection = {
        "astrbot": "4.27.0",
        "python": "3.12",
        "image_digest": shadow_digest,
        "baseline": "4.27.0",
    }
    row = build_external_review_request_record(
        artifact=_artifact(),
        plugin={"name": "astrbot_plugin_demo", "repo": "https://github.com/a/p"},
        precheck_run={
            "raw_result": {
                "metadata": {"name": "astrbot_plugin_demo"},
                "runtime_selection": selection,
            }
        },
        policy_row={"id": POLICY_ID, "policy": policy_payload},
        base_artifact=None,
        settings=_external_settings(),
        full_review_required=False,
        now=NOW,
    )
    wire = ReviewRequest.model_validate_json(bytes(row["request_body"]))
    runtime_targets = list(wire.technical_context.runtime_targets)
    assert {t.role for t in runtime_targets} == {"fixed", "shadow"}
    base = build_outcome_report(
        "clean_pass",
        request=wire,
        scope="full",
        sequence=2,
        now=NOW + timedelta(minutes=5),
        finding_file_sha256=FILE_SHA,
    )
    data = base.model_dump(mode="json")
    fixed_target = next(
        copy.deepcopy(c["target"])
        for c in data["checks"]
        if c["id"] == "runtime" and c["target"]["role"] == "fixed"
    )
    shadow_target = next(
        copy.deepcopy(c["target"])
        for c in data["checks"]
        if c["id"] == "runtime" and c["target"]["role"] == "shadow"
    )
    shared_rule = "RUN900_SHARED_RULE"
    common = {
        "check_id": "runtime",
        "rule_id": shared_rule,
        "category": "dangerous_execution",
        "message": "Same rule path line and message.",
        "suggestion": "",
        "path": "main.py",
        "line_start": 8,
        "line_end": 8,
        "file_sha256": FILE_SHA,
        "evidence_excerpt": "",
        "deterministic": True,
        "confidence": None,
    }
    formal_item = {**common, "severity": "high", "target": fixed_target}
    shadow_item = {**common, "severity": "critical", "target": shadow_target}
    data["findings"] = (
        [formal_item, shadow_item] if order == "formal_first" else [shadow_item, formal_item]
    )
    report = ReviewReport.model_validate(data)

    evidence = _materialize(row, report, policy_payload, selection)
    assert evidence.has_deterministic_blocker is True
    runs_by_id = {r["id"]: r for r in evidence.runs}
    materialized = [f for f in evidence.findings if f["rule_id"] == shared_rule]
    assert len(materialized) == 2
    assert len({f["fingerprint"] for f in materialized}) == 2
    formal_fp_item = next(f for f in materialized if f["severity"] == "high")
    shadow_fp_item = next(f for f in materialized if f["severity"] == "critical")
    assert runs_by_id[formal_fp_item["run_id"]]["coverage"]["target_role"] == "fixed"
    assert runs_by_id[shadow_fp_item["run_id"]]["coverage"]["target_role"] == "shadow"

    repo, _, _ = asyncio.run(_persist_report(row, report, policy_payload, selection))
    reloaded_runs = asyncio.run(repo.list_review_runs(ARTIFACT_ID, include_shadow=True))
    reloaded_findings = asyncio.run(repo.list_findings(ARTIFACT_ID))
    shadow_run_ids = {
        r["id"]
        for r in reloaded_runs
        if r["tool_name"] == "runtime-shadow"
        or (r.get("coverage") or {}).get("target_role") == "shadow"
    }
    formal_stored = [
        f
        for f in reloaded_findings
        if f["rule_id"] == shared_rule
        and f["severity"] == "high"
        and f["run_id"] not in shadow_run_ids
    ]
    assert len(formal_stored) == 1
    assert formal_stored[0]["deterministic"] is True

    evaluation = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        runs=reloaded_runs,
        findings=reloaded_findings,
        auto_approve_enabled=True,
    )
    assert evaluation.kind is RouteKind.AUTO_REJECT
    assert "deterministic_finding_reject" in evaluation.reason_codes

    outcome, after, routing_runs = _run_routing_stage(
        repo, policy_payload, tmp_path, suffix=f"p0-shadow-{order}"
    )
    assert outcome.kind.value == "completed"
    assert after["review_status"] == "rejected"
    latest_cov = routing_runs[-1]["coverage"]
    assert latest_cov["route"] == "auto_reject"
    assert "deterministic_finding_reject" in latest_cov["reason_codes"]


@pytest.mark.parametrize("order", ["triage_first", "static_first"])
def test_p0_n01_triage_high_not_overwritten_by_static_low_pipeline(
    tmp_path: Path, order: str
) -> None:
    from app.artifacts.external_review_evidence import _should_replace_finding

    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    base = _clean_report_with_extensions(row, include_pyright=False)
    data = base.model_dump(mode="json")
    common = {
        "rule_id": "PY902_CROSS_CHECK",
        "category": "dangerous_execution",
        "message": "Cross check identical base fields.",
        "suggestion": "",
        "path": "main.py",
        "line_start": 9,
        "line_end": 9,
        "file_sha256": FILE_SHA,
        "evidence_excerpt": "",
    }
    triage_item = {
        **common,
        "check_id": "triage_small_llm",
        "severity": "high",
        "deterministic": False,
        "confidence": 0.92,
    }
    static_item = {
        **common,
        "check_id": "static_ast_graph",
        "severity": "low",
        "deterministic": True,
        "confidence": None,
    }
    data["findings"] = (
        [triage_item, static_item] if order == "triage_first" else [static_item, triage_item]
    )
    report = ReviewReport.model_validate(data)

    evidence = _materialize(row, report, policy_payload)
    matched = [f for f in evidence.findings if f["rule_id"] == "PY902_CROSS_CHECK"]
    assert len(matched) == 2
    assert len({f["fingerprint"] for f in matched}) == 2
    triage_f = next(f for f in matched if f["source"] == "llm")
    static_f = next(f for f in matched if f["source"] == "static")
    assert triage_f["severity"] == "high"
    assert static_f["severity"] == "low"
    assert _should_replace_finding(static_f, triage_f) is True
    assert _should_replace_finding(triage_f, static_f) is False

    repo, _, _ = asyncio.run(_persist_report(row, report, policy_payload))
    reloaded_runs = asyncio.run(repo.list_review_runs(ARTIFACT_ID, include_shadow=True))
    reloaded_findings = asyncio.run(repo.list_findings(ARTIFACT_ID))
    stored_triage = [
        f for f in reloaded_findings if f["rule_id"] == "PY902_CROSS_CHECK" and f["source"] == "llm"
    ]
    stored_static = [
        f
        for f in reloaded_findings
        if f["rule_id"] == "PY902_CROSS_CHECK" and f["source"] == "static"
    ]
    assert len(stored_triage) == 1 and stored_triage[0]["severity"] == "high"
    assert len(stored_static) == 1 and stored_static[0]["severity"] == "low"

    evaluation = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        runs=reloaded_runs,
        findings=reloaded_findings,
        auto_approve_enabled=True,
    )
    assert evaluation.kind is RouteKind.MANUAL_REVIEW
    assert "finding_requires_manual_review" in evaluation.reason_codes

    _, after, routing_runs = _run_routing_stage(
        repo, policy_payload, tmp_path, suffix=f"p0-triage-{order}"
    )
    assert after["review_status"] == "pending_review"
    assert routing_runs[-1]["coverage"]["route"] == "manual_review"


@pytest.mark.parametrize(
    "error_code", ["sandbox_timeout", "runtime_target_incomplete", "execution_timeout"]
)
def test_p1_n01_started_runtime_failure_fail_closed_keeps_auto_reject(
    tmp_path: Path, error_code: str
) -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    policy_payload["routing"]["degraded_action"] = "fail_closed"
    row = _request_row(policy_payload)
    base = _clean_report_with_extensions(row, include_pyright=False)
    data = base.model_dump(mode="json")
    assert data.get("started_at")
    for check in data["checks"]:
        if check["id"] == "runtime":
            check["status"] = "failed"
            check["reason"] = error_code
            check["evidence"]["install"] = "failed"
    from pydantic import TypeAdapter

    from app.artifacts.external_review_contract import CheckResult

    adapter = TypeAdapter(CheckResult)
    parsed_checks = [adapter.validate_python(c) for c in data["checks"]]
    data.update(
        {
            "status": "failed",
            "error_code": error_code,
            "coverage": _build_coverage(_required_checks(base), parsed_checks).model_dump(
                mode="json"
            ),
            "findings": [],
            "recommendation": "manual_review",
            "summary": "Started runtime failed before sandbox timeout.",
        }
    )
    report = ReviewReport.model_validate(data)
    assert report.started_at is not None

    evidence = _materialize(row, report, policy_payload)
    raw_eval = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        runs=evidence.runs,
        findings=evidence.findings,
        auto_approve_enabled=True,
    )
    assert raw_eval.kind is RouteKind.AUTO_REJECT
    assert "policy_fail_closed" in raw_eval.reason_codes

    repo, _, _ = asyncio.run(_persist_report(row, report, policy_payload))
    _, after, routing_runs = _run_routing_stage(
        repo, policy_payload, tmp_path, suffix=f"p1-started-{error_code}"
    )
    assert after["review_status"] == "rejected"
    route_cov = routing_runs[-1]["coverage"]
    assert route_cov["route"] == "auto_reject"
    assert "policy_fail_closed" in route_cov["reason_codes"]
    assert "external_review_terminal_failed" not in route_cov["reason_codes"]


def test_p1_r01_partial_osv_omission_blocks_auto_approve() -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    report = _clean_report_with_extensions(
        row,
        include_pyright=False,
        osv_findings=[
            {
                "severity": "low",
                "rule_id": "GHSA-partial-plugin-1",
                "dependency_origin": "plugin",
            }
        ],
        osv_counts={
            "vulnerability_count": 2,
            "framework_vulnerability_count": 0,
            "plugin_vulnerability_count": 2,
        },
    )
    evidence = _materialize(row, report, policy_payload)
    assert any("osv_vulnerability_count_mismatch" in i for i in evidence.verification_issues)
    mismatched = [
        r
        for r in evidence.runs
        if r["type"] == "dependency"
        and r["coverage"].get("integrity_error") == "osv_vulnerability_count_mismatch"
    ]
    assert mismatched
    for run in mismatched:
        assert run["coverage"]["outcome"] == "degraded"
        assert run["coverage"]["complete"] is False

    result = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        runs=evidence.runs,
        findings=evidence.findings,
        auto_approve_enabled=True,
    )
    assert result.kind is not RouteKind.AUTO_APPROVE
    assert result.kind is RouteKind.MANUAL_REVIEW


def test_p1_r01_framework_partial_and_total_count_omission_detected() -> None:
    policy_payload = _policy_payload()
    row = _request_row(policy_payload)
    framework_partial = _clean_report_with_extensions(
        row,
        include_pyright=False,
        osv_findings=[
            {
                "severity": "medium",
                "rule_id": "GHSA-fw-partial-1",
                "dependency_origin": "framework",
            }
        ],
        osv_counts={
            "vulnerability_count": 2,
            "framework_vulnerability_count": 2,
            "plugin_vulnerability_count": 0,
        },
    )
    fw_ev = _materialize(row, framework_partial, policy_payload)
    assert any("osv_vulnerability_count_mismatch" in i for i in fw_ev.verification_issues)

    total_mismatch = _clean_report_with_extensions(
        row,
        include_pyright=False,
        osv_findings=[
            {
                "severity": "low",
                "rule_id": "GHSA-unlabeled-total-1",
                "dependency_origin": None,
            }
        ],
        osv_counts={"vulnerability_count": 2},
        omit_osv_attribution=True,
    )
    total_ev = _materialize(row, total_mismatch, policy_payload)
    assert any("osv_vulnerability_count_mismatch" in i for i in total_ev.verification_issues)

    legacy_clean = _clean_report_with_extensions(
        row,
        include_pyright=False,
        osv_findings=[
            {
                "severity": "low",
                "rule_id": "GHSA-legacy-ok-1",
                "dependency_origin": "plugin",
            }
        ],
        osv_counts={"vulnerability_count": 1},
        omit_osv_attribution=True,
    )
    # 模拟旧协议完全省略四个归因字段：序列化后的字典不再携带这些键。
    legacy_dict = legacy_clean.model_dump(mode="json")
    for check in legacy_dict["checks"]:
        if check["id"] == "osv_dependency":
            for key in (
                "framework_package_count",
                "plugin_package_count",
                "framework_vulnerability_count",
                "plugin_vulnerability_count",
            ):
                check["evidence"].pop(key, None)
    legacy_report = ReviewReport.model_validate(legacy_dict)
    legacy_ev = _materialize(row, legacy_report, policy_payload)
    assert not any("osv_vulnerability_count_mismatch" in i for i in legacy_ev.verification_issues)


_OSV_ATTRIBUTION_KEYS = (
    "framework_package_count",
    "plugin_package_count",
    "framework_vulnerability_count",
    "plugin_vulnerability_count",
)


def _custom_osv_report(
    row: Mapping[str, Any],
    items: list[dict[str, Any]],
    counts: Mapping[str, Any],
    *,
    omit_attribution: bool = False,
) -> ReviewReport:
    base = _clean_report_with_extensions(row, include_pyright=False)
    data = base.model_dump(mode="json")
    osv_check = next(c for c in data["checks"] if c["id"] == "osv_dependency")
    osv_check["evidence"].update(counts)
    if omit_attribution:
        for key in _OSV_ATTRIBUTION_KEYS:
            osv_check["evidence"].pop(key, None)
    target = osv_check["target"]
    findings: list[dict[str, Any]] = []
    for spec in items:
        item: dict[str, Any] = {
            "check_id": "osv_dependency",
            "rule_id": "GHSA-custom-osv-1",
            "severity": "low",
            "category": "dependency",
            "message": "Custom OSV finding.",
            "suggestion": "",
            "path": "main.py",
            "line_start": 3,
            "line_end": 3,
            "file_sha256": FILE_SHA,
            "deterministic": True,
            "confidence": None,
            "target": copy.deepcopy(target),
            "package_name": "requests",
            "package_version": "2.31.0",
            "advisory_id": "GHSA-custom-osv-1",
            "dependency_origin": "plugin",
        }
        item.update(spec)
        findings.append(item)
    data["findings"] = findings
    return ReviewReport.model_validate(data)


def test_p1_r01_duplicate_osv_identity_with_different_messages_degrades(
    tmp_path: Path,
) -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    report = _custom_osv_report(
        row,
        [
            {
                "message": "First report of the same vulnerability",
                "line_start": 3,
                "line_end": 3,
            },
            {
                "message": "Second different message for identical advisory triple",
                "line_start": 11,
                "line_end": 11,
            },
        ],
        {
            "vulnerability_count": 2,
            "framework_vulnerability_count": 0,
            "plugin_vulnerability_count": 2,
        },
    )
    evidence = _materialize(row, report, policy_payload)
    assert any("osv_vulnerability_count_mismatch" in i for i in evidence.verification_issues)
    osv_findings = [f for f in evidence.findings if f["rule_id"] == "GHSA-custom-osv-1"]
    assert len(osv_findings) == 2
    mismatched = [
        r
        for r in evidence.runs
        if r["type"] == "dependency"
        and r["coverage"].get("integrity_error") == "osv_vulnerability_count_mismatch"
    ]
    assert mismatched
    for run in mismatched:
        assert run["status"] == "failed"
        assert run["coverage"]["outcome"] == "degraded"
        assert run["coverage"]["complete"] is False

    evaluation = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        runs=evidence.runs,
        findings=evidence.findings,
        auto_approve_enabled=True,
    )
    assert evaluation.kind is not RouteKind.AUTO_APPROVE
    assert evaluation.kind is RouteKind.MANUAL_REVIEW

    repo, _, _ = asyncio.run(_persist_report(row, report, policy_payload))
    _, after, routing_runs = _run_routing_stage(repo, policy_payload, tmp_path, suffix="p1-dup-osv")
    assert after["review_status"] == "pending_review"
    assert routing_runs[-1]["coverage"]["route"] == "manual_review"


def test_p1_r01_distinct_osv_identities_keep_completed_and_auto_approve() -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    report = _custom_osv_report(
        row,
        [
            {"advisory_id": "GHSA-distinct-0001"},
            {"advisory_id": "GHSA-distinct-0002"},
        ],
        {
            "vulnerability_count": 2,
            "framework_vulnerability_count": 0,
            "plugin_vulnerability_count": 2,
        },
    )
    evidence = _materialize(row, report, policy_payload)
    assert evidence.verification_issues == []
    osv_findings = [f for f in evidence.findings if f["rule_id"] == "GHSA-custom-osv-1"]
    assert len(osv_findings) == 2
    for run in [r for r in evidence.runs if r["type"] == "dependency"]:
        assert run["status"] == "succeeded"
        assert run["coverage"]["outcome"] == "completed"
        assert "integrity_error" not in run["coverage"]
    evaluation = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        runs=evidence.runs,
        findings=evidence.findings,
        auto_approve_enabled=True,
    )
    assert evaluation.kind is RouteKind.AUTO_APPROVE


@pytest.mark.parametrize(
    ("name_a", "name_b", "version"),
    [
        ("Pillow", "pillow", "13.0.0"),
        ("my_pkg", "my-pkg", "1.2.3"),
        ("My_Pkg", "my.pkg", "1.2.3"),
    ],
)
def test_p1_r01_equivalent_osv_package_names_share_fingerprint(
    name_a: str, name_b: str, version: str
) -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    report = _custom_osv_report(
        row,
        [
            {
                "package_name": name_a,
                "package_version": version,
                "advisory_id": "GHSA-canon-fp-1",
            },
            {
                "package_name": name_b,
                "package_version": version,
                "advisory_id": "GHSA-canon-fp-1",
            },
        ],
        {
            "vulnerability_count": 1,
            "framework_vulnerability_count": 0,
            "plugin_vulnerability_count": 1,
        },
    )
    evidence = _materialize(row, report, policy_payload)
    osv_findings = [f for f in evidence.findings if f["rule_id"] == "GHSA-custom-osv-1"]
    assert len(osv_findings) == 1
    assert osv_findings[0]["metadata"]["dependency"]["name"] == name_a
    assert evidence.verification_issues == []

    evaluation = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        runs=evidence.runs,
        findings=evidence.findings,
        auto_approve_enabled=True,
    )
    assert evaluation.kind is RouteKind.AUTO_APPROVE


@pytest.mark.parametrize(
    ("name_a", "name_b", "version"),
    [
        ("Pillow", "pillow", "13.0.0"),
        ("my_pkg", "my-pkg", "1.2.3"),
    ],
)
def test_p1_r01_equivalent_osv_package_names_cannot_inflate_vulnerability_count(
    tmp_path: Path, name_a: str, name_b: str, version: str
) -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    report = _custom_osv_report(
        row,
        [
            {
                "package_name": name_a,
                "package_version": version,
                "advisory_id": "GHSA-canon-count-1",
                "message": f"Vulnerability reported for {name_a}",
                "line_start": 3,
                "line_end": 3,
            },
            {
                "package_name": name_b,
                "package_version": version,
                "advisory_id": "GHSA-canon-count-1",
                "message": f"Duplicate advisory entry for {name_b}",
                "line_start": 11,
                "line_end": 11,
            },
        ],
        {
            "vulnerability_count": 2,
            "framework_vulnerability_count": 0,
            "plugin_vulnerability_count": 2,
        },
    )
    evidence = _materialize(row, report, policy_payload)
    assert any("osv_vulnerability_count_mismatch" in i for i in evidence.verification_issues)
    osv_findings = [f for f in evidence.findings if f["rule_id"] == "GHSA-custom-osv-1"]
    assert len(osv_findings) == 2
    assert {f["metadata"]["dependency"]["name"] for f in osv_findings} == {name_a, name_b}

    mismatched = [
        r
        for r in evidence.runs
        if r["type"] == "dependency"
        and r["coverage"].get("integrity_error") == "osv_vulnerability_count_mismatch"
    ]
    assert mismatched
    for run in mismatched:
        assert run["status"] == "failed"
        assert run["coverage"]["outcome"] == "degraded"
        assert run["coverage"]["complete"] is False

    evaluation = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        runs=evidence.runs,
        findings=evidence.findings,
        auto_approve_enabled=True,
    )
    assert evaluation.kind is not RouteKind.AUTO_APPROVE
    assert evaluation.kind is RouteKind.MANUAL_REVIEW

    repo, _, _ = asyncio.run(_persist_report(row, report, policy_payload))
    _, after, routing_runs = _run_routing_stage(
        repo, policy_payload, tmp_path, suffix=f"canon-{name_b}"
    )
    assert after["review_status"] == "pending_review"
    assert routing_runs[-1]["coverage"]["route"] == "manual_review"


@pytest.mark.parametrize("missing_field", ["advisory_id", "package_name", "package_version", "all"])
@pytest.mark.parametrize("legacy_omit", [False, True])
def test_p1_r01_nonzero_counts_with_missing_osv_identity_trigger_integrity_issue(
    missing_field: str, legacy_omit: bool
) -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    spec = (
        {"advisory_id": None, "package_name": None, "package_version": None}
        if missing_field == "all"
        else {missing_field: None}
    )
    counts: dict[str, Any] = (
        {"vulnerability_count": 1}
        if legacy_omit
        else {
            "vulnerability_count": 1,
            "framework_vulnerability_count": 0,
            "plugin_vulnerability_count": 1,
        }
    )
    report = _custom_osv_report(row, [spec], counts, omit_attribution=legacy_omit)
    evidence = _materialize(row, report, policy_payload)
    assert any("osv_vulnerability_count_mismatch" in i for i in evidence.verification_issues)
    mismatched = [
        r
        for r in evidence.runs
        if r["type"] == "dependency"
        and r["coverage"].get("integrity_error") == "osv_vulnerability_count_mismatch"
    ]
    assert mismatched
    assert all(r["coverage"]["outcome"] == "degraded" for r in mismatched)
    evaluation = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        runs=evidence.runs,
        findings=evidence.findings,
        auto_approve_enabled=True,
    )
    assert evaluation.kind is not RouteKind.AUTO_APPROVE


def test_p2_n01_legacy_osv_attribution_omission_roundtrip_and_coverage() -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    legacy_report = _custom_osv_report(
        row,
        [{}],
        {"package_count": 42, "vulnerability_count": 1},
        omit_attribution=True,
    )
    checks = legacy_report.checks
    assert checks is not None
    evidence_model = next(c.evidence for c in checks if c.id is CheckId.OSV_DEPENDENCY)
    for key in _OSV_ATTRIBUTION_KEYS:
        assert getattr(evidence_model, key) is None
        assert key not in evidence_model.model_dump()
        assert key not in evidence_model.model_dump(mode="json")

    for payload in (legacy_report.model_dump(), legacy_report.model_dump(mode="json")):
        for check in payload["checks"]:
            if check["id"] == "osv_dependency":
                assert not (set(check["evidence"]) & set(_OSV_ATTRIBUTION_KEYS))
        assert ReviewReport.model_validate(payload) == legacy_report

    evidence = _materialize(row, legacy_report, policy_payload)
    assert not any("osv_vulnerability_count_mismatch" in i for i in evidence.verification_issues)
    dep_runs = [r for r in evidence.runs if r["type"] == "dependency"]
    assert len(dep_runs) == 1
    run = dep_runs[0]
    assert run["status"] == "succeeded"
    assert run["coverage"]["outcome"] == "completed"
    for container in (run["coverage"], run["raw_result"], public_review_run(run)["coverage"]):
        assert not (set(container) & set(_OSV_ATTRIBUTION_KEYS))
    assert "package_count" in run["coverage"] and run["coverage"]["package_count"] == 42
    assert run["coverage"]["vulnerability_count"] == 1

    repo, _, _ = asyncio.run(_persist_report(row, legacy_report, policy_payload))
    stored_runs = asyncio.run(repo.list_review_runs(ARTIFACT_ID, include_shadow=True))
    stored_dep = next(r for r in stored_runs if r["type"] == "dependency")
    assert not (set(public_review_run(stored_dep)["coverage"]) & set(_OSV_ATTRIBUTION_KEYS))

    explicit_report = _custom_osv_report(
        row,
        [{}],
        {
            "package_count": 42,
            "plugin_package_count": 32,
            "framework_package_count": 10,
            "vulnerability_count": 1,
            "plugin_vulnerability_count": 1,
            "framework_vulnerability_count": 0,
        },
    )
    explicit_ev = _materialize(row, explicit_report, policy_payload)
    explicit_dep = next(r for r in explicit_ev.runs if r["type"] == "dependency")
    assert explicit_dep["coverage"]["plugin_package_count"] == 32
    assert explicit_dep["coverage"]["framework_package_count"] == 10
    assert explicit_dep["coverage"]["plugin_vulnerability_count"] == 1
    assert explicit_dep["coverage"]["framework_vulnerability_count"] == 0
    assert not any("osv_vulnerability_count_mismatch" in i for i in explicit_ev.verification_issues)


@pytest.mark.parametrize("with_reviewer_error", [False, True])
def test_p1_r02_blocked_osv_count_mismatch_keeps_block_and_no_retry(
    with_reviewer_error: bool,
) -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    report = _clean_report_with_extensions(
        row,
        include_pyright=False,
        osv_findings=[
            {
                "severity": "low",
                "rule_id": "GHSA-blocked-count-1",
                "dependency_origin": "plugin",
            }
        ],
        osv_counts={
            "vulnerability_count": 2,
            "framework_vulnerability_count": 0,
            "plugin_vulnerability_count": 2,
        },
    )
    raw = report.model_dump(mode="json")
    block_reason = "dependency_policy_blocked"
    osv_seen = False
    for check in raw["checks"]:
        if check["id"] == "osv_dependency":
            osv_seen = True
            check["status"] = "blocked"
            check["reason"] = block_reason
    assert osv_seen
    from pydantic import TypeAdapter

    from app.artifacts.external_review_contract import CheckResult

    raw["status"] = "failed"
    raw["error_code"] = (
        "reviewer_internal_error" if with_reviewer_error else "dependency_policy_blocked"
    )
    raw["recommendation"] = "manual_review"
    adapter = TypeAdapter(CheckResult)
    adapter_checks = [adapter.validate_python(item) for item in raw["checks"]]
    raw["coverage"] = _build_coverage(_required_checks(report), adapter_checks).model_dump(
        mode="json"
    )
    blocked_report = ReviewReport.model_validate(raw)

    evidence = _materialize(row, blocked_report, policy_payload)
    assert evidence.has_deterministic_blocker is True
    assert evidence.retryable_failure is False
    assert any("osv_vulnerability_count_mismatch" in i for i in evidence.verification_issues)

    retry_row = {**dict(row), "request_state": "active"}
    assert build_retry_request(retry_row, evidence, NOW + timedelta(minutes=10)) is None

    blocked_runs = [
        r
        for r in evidence.runs
        if r["type"] == "dependency" and r["coverage"].get("outcome") == "blocked"
    ]
    assert len(blocked_runs) == 1
    blocked_run = blocked_runs[0]
    assert blocked_run["coverage"]["complete"] is False
    assert blocked_run["coverage"]["integrity_error"] == ("osv_vulnerability_count_mismatch")
    assert blocked_run["error_code"] == block_reason

    async def scenario() -> tuple[
        dict[str, Any],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        repo = InMemoryArtifactRepository()
        repo.artifacts[ARTIFACT_ID] = {**_artifact(), "review_status": "scanning"}
        created = await repo.create_external_review_request(copy.deepcopy(dict(row)))
        req_key = str(created["request_id"])
        repo.external_review_requests[req_key].update(
            {
                "request_state": "active",
                "phase": "running",
                "last_sequence": 1,
            }
        )
        next_attempt = build_retry_request(
            repo.external_review_requests[req_key],
            evidence,
            NOW + timedelta(minutes=6),
        )
        applied = await repo.apply_external_review_report(
            request_id=req_key,
            attempt=int(row["attempt"]),
            sequence=blocked_report.sequence,
            status=blocked_report.status.value,
            raw_body=blocked_report.model_dump_json().encode("utf-8"),
            body_sha256=hashlib.sha256(
                blocked_report.model_dump_json().encode("utf-8")
            ).hexdigest(),
            report=blocked_report.model_dump(mode="json"),
            evidence=evidence,
            next_attempt_payload=next_attempt,
            now=NOW + timedelta(minutes=6),
        )
        all_requests = await repo.list_external_review_requests(ARTIFACT_ID)
        runs = await repo.list_review_runs(ARTIFACT_ID, include_shadow=True)
        findings = await repo.list_findings(ARTIFACT_ID)
        return applied, all_requests, runs, findings

    applied, all_requests, stored_runs, stored_findings = asyncio.run(scenario())
    assert applied["applied"] is True
    assert not applied.get("superseded_by_request_id")
    assert len(all_requests) == 1
    assert all_requests[0]["request_state"] == "terminal"

    result = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        runs=stored_runs,
        findings=stored_findings,
        auto_approve_enabled=True,
    )
    assert result.kind is RouteKind.AUTO_REJECT
    assert "required_stage_blocked" in result.reason_codes
    assert "deterministic_finding_reject" not in result.reason_codes


def _unstarted_queue_timeout_report(row: Mapping[str, Any]) -> ReviewReport:
    from pydantic import TypeAdapter

    from app.artifacts.external_review_contract import CheckResult

    wire = ReviewRequest.model_validate_json(bytes(row["request_body"]))
    base = build_outcome_report(
        "clean_pass",
        request=wire,
        scope="full",
        sequence=2,
        now=NOW + timedelta(minutes=5),
        finding_file_sha256=FILE_SHA,
    )
    data = base.model_dump(mode="json")
    checks: list[dict[str, Any]] = []
    for original in data["checks"]:
        cid = original["id"]
        if cid == "archive_verify":
            evidence: dict[str, Any] = {"scope": "unverified"}
        elif cid == "static_ast_graph":
            evidence = {
                "static": {"ruleset_version": "py-rules-v3"},
                "import_graph": {"tool_version": "import-graph-v2"},
            }
        elif cid == "runtime":
            evidence = {
                "install": "skipped",
                "smoke": "skipped",
                "network": "skipped",
            }
        elif cid == "egress_observation":
            evidence = {"install_profile": "pypi-only-v1", "events": []}
        else:
            evidence = {}
        item: dict[str, Any] = {
            "id": cid,
            "status": "skipped",
            "duration_ms": 0,
            "version": "not-executed",
            "reason": "queue_timeout",
            "evidence": evidence,
        }
        if original.get("target") is not None:
            item["target"] = original["target"]
        checks.append(item)

    adapter = TypeAdapter(CheckResult)
    parsed_checks = [adapter.validate_python(item) for item in checks]
    data.update(
        {
            "status": "failed",
            "error_code": "queue_timeout",
            "completed_at": _iso(NOW + timedelta(minutes=5)),
            "source_verification": {"scope": "unverified"},
            "checks": checks,
            "coverage": _build_coverage(_required_checks(base), parsed_checks).model_dump(
                mode="json"
            ),
            "findings": [],
            "recommendation": "manual_review",
            "summary": "Queue deadline elapsed before the request started.",
            "key_points": [],
        }
    )
    data.pop("started_at", None)
    return ReviewReport.model_validate(data)


def _started_queue_timeout_failed_runtime_report(row: Mapping[str, Any]) -> ReviewReport:
    from pydantic import TypeAdapter

    from app.artifacts.external_review_contract import CheckResult

    base = _unstarted_queue_timeout_report(row)
    data = base.model_dump(mode="json")
    data["started_at"] = _iso(NOW + timedelta(minutes=1))
    data["summary"] = "Runtime started and failed before queue timeout."
    failed_runtime = False
    for check in data["checks"]:
        target = check.get("target") or {}
        if check["id"] == "runtime" and target.get("role") == "fixed" and not failed_runtime:
            check["status"] = "failed"
            check["reason"] = "sandbox_timeout"
            check["evidence"] = {
                "install": "failed",
                "smoke": "skipped",
                "network": "skipped",
            }
            failed_runtime = True
    assert failed_runtime
    parsed_checks = [TypeAdapter(CheckResult).validate_python(c) for c in data["checks"]]
    data["coverage"] = _build_coverage(_required_checks(base), parsed_checks).model_dump(
        mode="json"
    )
    return ReviewReport.model_validate(data)


def test_p1_n01_terminal_report_persists_started_at_without_overwrite() -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    row = _request_row(policy_payload)
    report = _started_queue_timeout_failed_runtime_report(row)

    async def apply_to_repo(
        existing_started: datetime | None,
        payload: ReviewReport,
        queued_at: datetime | None = None,
    ) -> Any:
        repo = InMemoryArtifactRepository()
        repo.artifacts[ARTIFACT_ID] = {**_artifact(), "review_status": "scanning"}
        req_key = str(row["request_id"])
        repo.external_review_requests[req_key] = {
            **copy.deepcopy(dict(row)),
            "request_state": "active",
            "phase": "queued",
            "last_sequence": 0,
            "queued_at": queued_at or row.get("queued_at"),
            "started_at": existing_started,
            "created_at": NOW.isoformat(),
            "updated_at": NOW.isoformat(),
        }
        raw_body = json.dumps(
            payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        applied = await repo.apply_external_review_report(
            request_id=req_key,
            attempt=int(row["attempt"]),
            sequence=payload.sequence,
            status=payload.status.value,
            raw_body=raw_body,
            body_sha256=hashlib.sha256(raw_body).hexdigest(),
            report=payload.model_dump(mode="json"),
            evidence=_materialize(row, payload, policy_payload),
            now=NOW + timedelta(minutes=6),
        )
        assert applied["applied"] is True, applied
        return repo.external_review_requests[req_key]["started_at"]

    stored = asyncio.run(apply_to_repo(None, report))
    assert stored is not None
    assert stored == report.started_at

    prior = NOW + timedelta(seconds=30)
    assert asyncio.run(apply_to_repo(prior, report)) == prior

    started_at = report.started_at
    assert started_at is not None
    later_queued = started_at + timedelta(seconds=10)
    assert asyncio.run(apply_to_repo(None, report, later_queued)) == later_queued

    unstarted = _unstarted_queue_timeout_report(row)
    assert asyncio.run(apply_to_repo(None, unstarted)) is None


def test_p1_n01_started_queue_timeout_runtime_failure_keeps_fail_closed_auto_reject(
    tmp_path: Path,
) -> None:
    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    policy_payload["routing"]["degraded_action"] = "fail_closed"
    row = _request_row(policy_payload)
    report = _started_queue_timeout_failed_runtime_report(row)
    req_key = str(row["request_id"])

    repo, _, _ = asyncio.run(_persist_report(row, report, policy_payload))
    stored_req = repo.external_review_requests[req_key]
    assert stored_req["started_at"] is not None
    _, after, routing_runs = _run_routing_stage(
        repo, policy_payload, tmp_path, suffix="p1-started-qt"
    )
    assert after["review_status"] == "rejected"
    route_cov = routing_runs[-1]["coverage"]
    assert route_cov["route"] == "auto_reject"
    assert "policy_fail_closed" in route_cov["reason_codes"]
    assert "external_review_terminal_failed" not in route_cov["reason_codes"]

    # Even if an existing request row still lacks started_at, failed check runs keep fail_closed.
    repo_no_start, _, _ = asyncio.run(_persist_report(row, report, policy_payload))
    repo_no_start.external_review_requests[req_key]["started_at"] = None
    _, after_no_start, routing_runs_no_start = _run_routing_stage(
        repo_no_start, policy_payload, tmp_path, suffix="p1-started-qt-null-row"
    )
    assert after_no_start["review_status"] == "rejected"
    route_cov_no_start = routing_runs_no_start[-1]["coverage"]
    assert route_cov_no_start["route"] == "auto_reject"
    assert "policy_fail_closed" in route_cov_no_start["reason_codes"]
    assert "external_review_terminal_failed" not in route_cov_no_start["reason_codes"]


@pytest.mark.parametrize("blocker", [None, "finding", "stage"])
def test_p1_r03_fail_closed_unstarted_queue_timeout_routes_manual_unless_blocked(
    tmp_path: Path, blocker: str | None
) -> None:
    import logging

    from app.artifacts.stages import RoutingStage, StageContext, StageOutcomeKind
    from app.artifacts.storage import LocalArtifactStorage

    policy_payload = _policy_payload(manual_review_at="medium", deterministic_reject_at="high")
    policy_payload["routing"]["degraded_action"] = "fail_closed"
    row = _request_row(policy_payload)
    report = _unstarted_queue_timeout_report(row)
    evidence = _materialize(row, report, policy_payload)

    raw_eval = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=parse_review_policy(policy_payload),
        runs=evidence.runs,
        findings=evidence.findings,
        auto_approve_enabled=True,
    )
    assert raw_eval.kind is RouteKind.AUTO_REJECT
    assert raw_eval.reason_codes == ("required_stage_degraded", "policy_fail_closed")

    async def scenario() -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
        repo, _, _ = await _persist_report(row, report, policy_payload)
        repo.policies[POLICY_ID] = {
            "id": POLICY_ID,
            "version": "ext-policy-v1",
            "schema_version": "1",
            "status": "active",
            "policy": policy_payload,
            "policy_sha256": review_policy_sha256(parse_review_policy(policy_payload)),
        }
        repo.artifacts[ARTIFACT_ID]["review_status"] = "scanning"
        if blocker == "finding":
            static_run = next(r for r in repo.runs.values() if r["type"] == "static")
            await repo.replace_findings(
                ARTIFACT_ID,
                static_run["id"],
                [
                    {
                        "fingerprint": "fp-independent-fail-closed-critical",
                        "rule_id": "PY999_INDEPENDENT",
                        "severity": "critical",
                        "category": "dangerous_execution",
                        "message": "Independent confirmed critical static finding",
                        "source": "static",
                        "deterministic": True,
                        "status": "open",
                    }
                ],
            )
        elif blocker == "stage":
            static_run = next(r for r in repo.runs.values() if r["type"] == "static")
            static_run["status"] = "succeeded"
            static_run["coverage"].update(
                {
                    "outcome": "blocked",
                    "complete": True,
                    "error_code": "static_policy_blocked",
                }
            )
            static_run["error_code"] = "static_policy_blocked"

        current = await repo.get_artifact(ARTIFACT_ID)
        assert current is not None
        policy_row = repo.policies[POLICY_ID]
        context = StageContext.create(
            job={
                "id": f"job-qt-fc-{blocker or 'none'}",
                "artifact_id": ARTIFACT_ID,
                "type": "route_review",
                "attempts": 1,
                "policy_version_id": POLICY_ID,
                "payload": {},
            },
            artifact=current,
            policy=policy_row,
            repository=repo,
            storage=LocalArtifactStorage(tmp_path, "https://cdn.example.test"),
            tools={},
            logger=logging.getLogger("test-queue-timeout-fail-closed"),
        )
        outcome = await RoutingStage(auto_approve_enabled=True).execute(context)
        after = await repo.get_artifact(ARTIFACT_ID)
        assert after is not None
        routing_runs = [
            r
            for r in await repo.list_review_runs(ARTIFACT_ID, include_shadow=True)
            if r["type"] == "routing"
        ]
        return outcome, after, routing_runs

    outcome, after, routing_runs = asyncio.run(scenario())
    assert outcome.kind is StageOutcomeKind.COMPLETED
    assert len(routing_runs) == 1 and routing_runs[0]["status"] == "succeeded"
    reasons = routing_runs[0]["coverage"]["reason_codes"]
    if blocker is None:
        assert after["review_status"] == "pending_review"
        assert routing_runs[0]["coverage"]["route"] == "manual_review"
        assert "external_review_terminal_failed" in reasons
        assert "policy_fail_closed" not in reasons
        assert "queue_timeout" in outcome.summary
    elif blocker == "finding":
        assert after["review_status"] == "rejected"
        assert routing_runs[0]["coverage"]["route"] == "auto_reject"
        assert "deterministic_finding_reject" in reasons
        assert "external_review_terminal_failed" not in reasons
    else:
        assert after["review_status"] == "rejected"
        assert routing_runs[0]["coverage"]["route"] == "auto_reject"
        assert "required_stage_blocked" in reasons
        assert "external_review_terminal_failed" not in reasons


class _HealthOpsRepo:
    def __init__(
        self,
        heartbeats: list[dict[str, Any]],
        *,
        latest_runs: list[dict[str, Any]] | None = None,
        active_policy: dict[str, Any] | None = None,
    ) -> None:
        self._heartbeats = heartbeats
        self._latest_runs = latest_runs or []
        self._active_policy = active_policy

    async def list_review_worker_heartbeats(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._heartbeats[:limit]

    async def list_latest_review_tool_runs(self) -> list[dict[str, Any]]:
        return self._latest_runs

    async def get_active_review_policy(self) -> dict[str, Any] | None:
        return self._active_policy

    async def get_review_observability_snapshot(self, since: datetime) -> dict[str, Any]:
        return {
            "window_started_at": since,
            "queue": [],
            "stages": [],
            "manual_wait": {},
            "routing": [],
            "revoke": [],
        }


def _make_health_runtime(
    policy_payload: Mapping[str, Any] | None,
    heartbeats: list[dict[str, Any]],
    *,
    latest_runs: list[dict[str, Any]] | None = None,
    reviewer_id: str = "rev-health-a",
) -> ArtifactRuntime:
    base_cfg = load_settings({}).artifacts
    cfg = replace(
        base_cfg,
        review=replace(base_cfg.review, enabled=True, auto_approve_enabled=True),
        external_review=replace(base_cfg.external_review, reviewer_id=reviewer_id),
    )
    active = None
    if policy_payload is not None:
        policy_model = parse_review_policy(policy_payload)
        sha = review_policy_sha256(policy_model)
        active = {
            "id": POLICY_ID,
            "version": "v1",
            "policy": policy_model.model_dump(mode="json"),
            "policy_sha256": sha,
            "validation_summary": {"valid": True, "policy_sha256": sha},
        }
    return ArtifactRuntime(
        config=cfg,
        settings=_external_runtime_settings(auto_approve_enabled=True),
        database_url="",
        store=None,
        repository=_HealthOpsRepo(heartbeats, latest_runs=latest_runs, active_policy=active),
        clock=lambda: NOW,
    )


def test_p2_r03_worker_projection_only_counts_target_reviewer() -> None:
    row_a_offline = {
        "worker_kind": "external_reviewer",
        "worker_id": "rev-target-a",
        "instance_id": "inst-a",
        "live": False,
        "observed_at": _iso(NOW - timedelta(hours=2)),
        "capacity": 2,
        "active_count": 0,
        "queue_length": 0,
        "components": {"reviewer": {"ready": False, "reason": "offline"}},
    }
    row_b_online = {
        "worker_kind": "external_reviewer",
        "worker_id": "rev-other-b",
        "instance_id": "inst-b",
        "live": True,
        "observed_at": _iso(NOW),
        "capacity": 8,
        "active_count": 3,
        "queue_length": 5,
        "components": {"reviewer": {"ready": True, "reason": ""}},
    }
    artifact_worker = {
        "worker_kind": "artifact_worker",
        "worker_id": "art-worker-1",
        "instance_id": "inst-w",
        "live": True,
        "observed_at": _iso(NOW),
        "capacity": 4,
        "active_count": 1,
        "queue_length": 1,
        "components": {},
    }
    rows = [row_a_offline, row_b_online, artifact_worker]

    projected = {
        item["kind"]: item
        for item in _worker_health_projection(
            rows, heartbeat_error=False, reviewer_id="rev-target-a"
        )
    }
    ext = projected["external_reviewer"]
    assert ext["ready"] is False
    assert ext["status"] == "degraded"
    assert ext["live_instances"] == 0
    assert ext["capacity"] == 0
    assert ext["active_count"] == 0
    assert ext["queue_length"] == 0
    assert projected["artifact_worker"]["live_instances"] == 1
    assert projected["artifact_worker"]["capacity"] == 4

    global_ext = {
        item["kind"]: item for item in _worker_health_projection(rows, heartbeat_error=False)
    }["external_reviewer"]
    assert global_ext["capacity"] == 8  # 仅作对照：不过滤时会借到 B 的容量

    policy_payload = _policy_payload()
    runtime = _make_health_runtime(policy_payload, rows, reviewer_id="rev-target-a")
    status = asyncio.run(runtime.review_operations_status())
    ReviewOperationsResponse.model_validate(status)
    workers = {w["kind"]: w for w in status["health"]["workers"]}
    assert workers["external_reviewer"]["ready"] is False
    assert workers["external_reviewer"]["capacity"] == 0
    assert workers["external_reviewer"]["queue_length"] == 0
    assert workers["external_reviewer"]["live_instances"] == 0


def test_p2_r04_stale_legacy_heartbeat_and_missing_component_not_refreshed_by_runs() -> None:
    policy_payload = _readiness_policy().model_dump(mode="json")
    latest_runs = [
        {
            "type": "dependency",
            "completed_at": _iso(NOW - timedelta(hours=1)),
            "coverage": {"advisory_generated_at": _iso(NOW - timedelta(hours=1))},
        },
        {
            "type": "yara",
            "completed_at": _iso(NOW - timedelta(hours=1)),
            "coverage": {"ruleset_activated_at": _iso(NOW - timedelta(hours=1))},
        },
    ]
    stale_hb_row = _instance_row(
        _heartbeat(
            reviewer_id="rev-health-a",
            ruleset_updated_at=NOW - timedelta(hours=72),
            tool_versions={"reviewer": "1.2", "yara": "4.5", "osv": "0.9"},
        )
    )
    health = _resolved_tool_health(
        parse_review_policy(policy_payload),
        [stale_hb_row],
        latest_runs,
        heartbeat_error=False,
        require_freshness=True,
        reviewer_id="rev-health-a",
        now=NOW,
    )
    for tool in ("yara_offline", "osv_dependency", "yara", "dependency"):
        assert health[tool]["freshness"] == "stale"
        assert health[tool]["ready"] is False
        assert health[tool]["data_updated_at"] == _iso(NOW - timedelta(hours=72))

    runtime = _make_health_runtime(policy_payload, [stale_hb_row], latest_runs=latest_runs)
    ops = asyncio.run(runtime.review_operations_status())
    ReviewOperationsResponse.model_validate(ops)
    tools = {item["name"]: item for item in ops["health"]["tools"]}
    for name in ("yara_offline", "osv_dependency"):
        assert tools[name]["freshness"] == "stale"
        assert tools[name]["ready"] is False
        assert tools[name]["status"] != "ready"

    # 组件完全缺失时也不借历史运行时间：freshness 为 unknown、时间戳为空。
    missing_osv_row = _instance_row(
        _heartbeat(
            reviewer_id="rev-health-a",
            ruleset_updated_at=NOW - timedelta(minutes=5),
            tool_versions={"reviewer": "1.2", "yara": "4.5"},
        )
    )
    missing_health = _resolved_tool_health(
        parse_review_policy(policy_payload),
        [missing_osv_row],
        latest_runs,
        heartbeat_error=False,
        require_freshness=True,
        reviewer_id="rev-health-a",
        now=NOW,
    )
    assert missing_health["osv_dependency"]["ready"] is False
    assert missing_health["osv_dependency"]["freshness"] == "unknown"
    assert missing_health["osv_dependency"]["data_updated_at"] == ""

    missing_ops = asyncio.run(
        _make_health_runtime(
            policy_payload, [missing_osv_row], latest_runs=latest_runs
        ).review_operations_status()
    )
    missing_tools = {item["name"]: item for item in missing_ops["health"]["tools"]}
    assert missing_tools["osv_dependency"]["freshness"] == "unknown"
    assert missing_tools["osv_dependency"]["data_updated_at"] is None
    assert missing_tools["osv_dependency"]["ready"] is False


def test_p2_r05_optional_ocr_health_matches_readiness_and_route() -> None:
    policy_payload = _policy_payload()
    policy_payload["ocr"] = {"mode": "optional", "min_skip_confidence": 0.95}
    policy_model = parse_review_policy(policy_payload)
    fresh = NOW - timedelta(minutes=5)
    comps: dict[str, Any] = {
        "reviewer": {"ready": True, "reason": "", "version": "1.2", "data_updated_at": _iso(fresh)},
    }
    for name in (
        "runtime",
        "archive_verify",
        "static_ast_graph",
        "osv_dependency",
        "triage_small_llm",
    ):
        comps[name] = {
            "ready": True,
            "reason": "",
            "version": "1.0",
            "data_updated_at": _iso(fresh),
        }
    hb_row = {
        "worker_kind": "external_reviewer",
        "worker_id": "rev-health-a",
        "instance_id": "inst-a",
        "live": True,
        "observed_at": _iso(NOW),
        "ruleset_updated_at": _iso(fresh),
        "components": comps,
    }

    issues = asyncio.run(
        check_external_reviewer_readiness(
            _StaticHeartbeatRepo([hb_row]), policy_model, reviewer_id="rev-health-a", now=NOW
        )
    )
    assert issues == []

    runtime = _make_health_runtime(policy_payload, [hb_row])
    status = asyncio.run(runtime.review_operations_status())
    model = ReviewOperationsResponse.model_validate(status)
    assert status["health"]["review"]["ready"] is True
    assert status["health"]["review"]["auto_approve_effective"] is True
    assert model.health.review.auto_approve_effective is True
    ocr_tools = [t for t in model.health.tools if t.name == "ocr_deep_review"]
    assert len(ocr_tools) == 1
    assert ocr_tools[0].enabled is True
    assert ocr_tools[0].ready is False

    # 同策略下可选 OCR 合法跳过时路由可 AUTO_APPROVE。
    row = _request_row(policy_payload)
    wire = ReviewRequest.model_validate_json(bytes(row["request_body"]))
    ocr_report = build_outcome_report(
        "ocr_optional_skip_valid",
        request=wire,
        scope="full",
        sequence=2,
        now=NOW + timedelta(minutes=5),
        finding_file_sha256=FILE_SHA,
    )
    evidence = materialize_review_report(
        report=ocr_report,
        request_row=row,
        artifact=_artifact(),
        policy=policy_model,
        artifact_files=[
            {"id": "file_main", "path": "main.py", "sha256": FILE_SHA, "line_count": 50}
        ],
        precheck_selection_data={},
    )
    route = RoutingEvaluator().evaluate(
        artifact=_artifact(),
        policy=policy_model,
        runs=evidence.runs,
        findings=evidence.findings,
        auto_approve_enabled=True,
    )
    assert route.kind is RouteKind.AUTO_APPROVE

    # 对照：OCR 为 required 且心跳不含 OCR 时，激活与健康门禁均不放行。
    required_payload = _policy_payload(
        stages=[
            "archive_verify",
            "static",
            "runtime",
            "dependency",
            "triage_small_llm",
            "ocr_deep_review",
        ]
    )
    required_payload["ocr"] = {"mode": "required", "min_skip_confidence": 0.95}
    required_policy = parse_review_policy(required_payload)
    req_issues = asyncio.run(
        check_external_reviewer_readiness(
            _StaticHeartbeatRepo([hb_row]),
            required_policy,
            reviewer_id="rev-health-a",
            now=NOW,
        )
    )
    assert any(item["path"] == "tools.ocr_deep_review" for item in req_issues)
    req_status = asyncio.run(
        _make_health_runtime(required_payload, [hb_row]).review_operations_status()
    )
    assert req_status["health"]["review"]["auto_approve_effective"] is False


def test_health_never_stitches_across_same_reviewer_instances() -> None:
    policy_payload = _policy_payload(
        stages=[
            "archive_verify",
            "static",
            "runtime",
            "yara",
            "dependency",
            "triage_small_llm",
        ]
    )
    policy_payload["malware"] = {
        "clamav": False,
        "yara_ruleset": "bundle-2026-12",
        "max_database_age_hours": 24,
    }
    policy_payload["dependency"] = {"enabled": True, "max_data_age_hours": 24}
    policy = parse_review_policy(policy_payload)
    fresh = NOW - timedelta(minutes=5)

    def make_row(
        instance_id: str,
        tools: dict[str, str],
        timestamps: dict[str, datetime],
        *,
        sampled_at: datetime = NOW,
    ) -> dict[str, Any]:
        row = _instance_row(
            _heartbeat(
                reviewer_id="rev-shared",
                instance_id=instance_id,
                heartbeat_id=f"hb-{instance_id}",
                sampled_at=sampled_at,
                ruleset_updated_at=fresh,
                tool_versions=tools,
                component_data_updated_at=timestamps,
            )
        )
        row["observed_at"] = _iso(sampled_at)
        return row

    common_tools = {
        "reviewer": "1.2.0",
        "runtime": "rt-1",
        "archive_verify": "av-1",
        "static": "st-1",
        "triage_small_llm": "triage-1",
    }
    row_a = make_row(
        "inst-a",
        {**common_tools, "yara": "yara-only-a"},
        {"yara_offline": fresh},
    )
    row_b = make_row(
        "inst-b",
        {**common_tools, "osv": "osv-only-b"},
        {"osv_dependency": fresh},
    )
    assert row_a["worker_id"] == row_b["worker_id"] == "rev-shared"
    assert row_a["live"] is True and row_b["live"] is True

    # 对照：单台完整实例可以满足策略并开启有效自动批准。
    full_row = make_row(
        "inst-full",
        {**common_tools, "yara": "yara-full", "osv": "osv-full"},
        {"yara_offline": fresh, "osv_dependency": fresh},
    )
    full_status = asyncio.run(
        _make_health_runtime(
            policy_payload, [full_row], reviewer_id="rev-shared"
        ).review_operations_status()
    )
    assert full_status["health"]["review"]["ready"] is True
    assert full_status["health"]["review"]["auto_approve_effective"] is True
    assert (
        asyncio.run(
            check_external_reviewer_readiness(
                _StaticHeartbeatRepo([row_a, row_b, full_row]),
                policy,
                reviewer_id="rev-shared",
                now=NOW,
            )
        )
        == []
    )

    other_full_row = {**full_row, "worker_id": "rev-other", "instance_id": "inst-other"}

    # A 缺 OSV、B 缺 YARA：无论顺序如何都不得跨实例拼接出完整能力，也不借用其他 reviewer。
    for rows, expected_missing, expected_yara_ready, expected_osv_ready in (
        ([row_a, row_b], "osv_dependency_missing", True, False),
        ([row_b, row_a], "yara_offline_missing", False, True),
    ):
        combined_rows = [other_full_row, *rows]
        status = asyncio.run(
            _make_health_runtime(
                policy_payload, combined_rows, reviewer_id="rev-shared"
            ).review_operations_status()
        )
        model = ReviewOperationsResponse.model_validate(status)
        review = status["health"]["review"]
        assert review["ready"] is False
        assert review["degraded"] is True
        assert review["auto_approve_effective"] is False
        assert model.health.review.auto_approve_effective is False

        components = review["components"]
        assert components["yara"]["ready"] is expected_yara_ready
        assert components["dependency"]["ready"] is expected_osv_ready
        assert not (components["yara"]["ready"] and components["dependency"]["ready"])

        tools = {item["name"]: item for item in status["health"]["tools"]}
        assert tools["yara_offline"]["ready"] is expected_yara_ready
        assert tools["osv_dependency"]["ready"] is expected_osv_ready
        if expected_yara_ready:
            assert tools["yara_offline"]["version"] == "yara-only-a"
            assert tools["yara_offline"]["data_updated_at"] == _iso(fresh)
            assert tools["osv_dependency"]["version"] != "osv-only-b"
            assert tools["osv_dependency"]["data_updated_at"] is None
            assert tools["osv_dependency"]["freshness"] == "unknown"
        else:
            assert tools["osv_dependency"]["version"] == "osv-only-b"
            assert tools["osv_dependency"]["data_updated_at"] == _iso(fresh)
            assert tools["yara_offline"]["version"] != "yara-only-a"
            assert tools["yara_offline"]["data_updated_at"] is None
            assert tools["yara_offline"]["freshness"] == "unknown"

        issues = asyncio.run(
            check_external_reviewer_readiness(
                _StaticHeartbeatRepo(combined_rows),
                policy,
                reviewer_id="rev-shared",
                now=NOW,
            )
        )
        assert [item["code"] for item in issues] == [expected_missing]

    # 混入第三台完整达标实例时优先选中完整实例。
    mixed_status = asyncio.run(
        _make_health_runtime(
            policy_payload, [row_b, full_row, row_a], reviewer_id="rev-shared"
        ).review_operations_status()
    )
    assert mixed_status["health"]["review"]["ready"] is True
    assert mixed_status["health"]["review"]["auto_approve_effective"] is True
    mixed_tools = {item["name"]: item for item in mixed_status["health"]["tools"]}
    assert mixed_tools["yara_offline"]["version"] == "yara-full"
    assert mixed_tools["osv_dependency"]["version"] == "osv-full"
