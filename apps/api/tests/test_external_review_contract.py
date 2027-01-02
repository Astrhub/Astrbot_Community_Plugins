"""The External Review Protocol v1.2 contract directory must stay identical to the wire models."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import importlib.util
import json
import os
import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from app.artifacts import external_review_contract as contract
from app.artifacts import external_review_signing as signing
from app.artifacts.archive import ArchivePrechecker
from app.config import load_settings

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACT_DIR = REPO_ROOT / "docs" / "contracts" / "external-review" / contract.CONTRACT_RELEASE
SCRIPT_PATH = REPO_ROOT / "scripts" / "build_external_review_contract.py"
MODELS: dict[str, type] = {
    name: getattr(contract, name)
    for name in (
        "ReviewRequest",
        "ReviewRequestAccepted",
        "ReviewReport",
        "ReviewerHeartbeat",
        "ReviewerHeartbeatResult",
        "CallbackResult",
        "ProtocolError",
        "ReviewHeaders",
    )
}


def _load_builder() -> Any:
    spec = importlib.util.spec_from_file_location("build_external_review_contract", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    loader = spec.loader
    assert loader is not None
    loader.exec_module(module)
    return module


def _read_json(relative: str) -> Any:
    return json.loads((CONTRACT_DIR / relative).read_text(encoding="utf-8"))


def _key_ring(vectors: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    ring: dict[str, dict[str, Any]] = {}
    senders = vectors["senders"]
    if not isinstance(senders, Mapping):
        raise AssertionError("signing vectors must contain a sender mapping")
    for name, sender in senders.items():
        key = Ed25519PrivateKey.from_private_bytes(
            bytes.fromhex(vectors["keys"][name]["seed_hex"])
        ).public_key()
        assert signing.public_bytes(key).hex() == vectors["keys"][name]["public_key_hex"]
        ring.setdefault(sender["sender"], {})[sender["key_id"]] = key
    return ring


def _nonce_consumer(case: Mapping[str, Any]) -> Any:
    seen: set[tuple[str, str, str]] = set()

    async def consume(sender: str, key_id: str, nonce: str) -> bool:
        if case.get("replay_nonce"):
            return False
        key = (sender, key_id, nonce)
        if key in seen:
            return False
        seen.add(key)
        return True

    return consume


async def _verify_case(vectors: Mapping[str, Any], case: Mapping[str, Any]) -> None:
    await signing.verify_request(
        headers=case["headers"],
        method=case["method"],
        path=str(case.get("verify_path", case["path"])),
        body=str(case.get("verify_body", case["body"])).encode("utf-8"),
        senders=_key_ring(vectors),
        consume_nonce=_nonce_consumer(case),
        now=datetime.fromtimestamp(int(vectors["timestamp"]), UTC)
        + timedelta(seconds=int(case.get("now_offset_seconds", 0))),
    )


def test_generated_contract_directory_matches_the_wire_models() -> None:
    assert _load_builder().check() == 0


def test_manifest_lists_every_contract_file_with_its_digest() -> None:
    listed = {item["path"]: item["sha256"] for item in _read_json("manifest.json")["files"]}
    actual = {
        relative: hashlib.sha256((CONTRACT_DIR / relative).read_bytes()).hexdigest()
        for relative in sorted(
            path.relative_to(CONTRACT_DIR).as_posix()
            for path in CONTRACT_DIR.rglob("*")
            if path.is_file()
        )
        if relative != "manifest.json"
    }
    assert listed == actual


@pytest.mark.parametrize("name", sorted(_read_json("examples/index.json")))
def test_example_payload_matches_its_documented_expectation(name: str) -> None:
    entry = _read_json("examples/index.json")[name]
    payload = _read_json(f"examples/{name}")
    model = MODELS[entry["model"]]
    if entry["expect"] == "valid":
        model.model_validate(payload)
        return
    with pytest.raises(ValidationError):
        model.model_validate(payload)


@pytest.mark.parametrize("index", range(len(_read_json("vectors/signing.json")["cases"])), ids=str)
def test_signing_vector_authenticates_as_documented(index: int) -> None:
    vectors = _read_json("vectors/signing.json")
    case = vectors["cases"][index]
    if case["expect"] != "valid":
        with pytest.raises(signing.SignatureError) as error:
            asyncio.run(_verify_case(vectors, case))
        assert error.value.code == case["expect"]
        return
    if "signing_lines" in case:
        stamp = case["headers"][contract.HEADER_TIMESTAMP]
        nonce = case["headers"][contract.HEADER_NONCE]
        body = str(case["body"]).encode("utf-8")
        assert case["signing_lines"] == contract.signing_payload(
            case["method"], case["path"], stamp, nonce, body
        ).decode("utf-8").split("\n")
        assert case["signature"] == case["headers"][contract.HEADER_SIGNATURE]
    asyncio.run(_verify_case(vectors, case))


def test_nonce_store_failure_is_not_treated_as_a_replay() -> None:
    async def unavailable(sender: str, key_id: str, nonce: str) -> bool:
        raise signing.NonceStoreUnavailable("redis down")

    async def run() -> None:
        key = Ed25519PrivateKey.generate()
        headers = signing.build_headers(
            key_id="k",
            sender="market",
            private_key=key,
            method="POST",
            path=contract.CALLBACK_PATH,
            body=b"{}",
        )
        with pytest.raises(signing.NonceStoreUnavailable):
            await signing.verify_request(
                headers=headers,
                method="POST",
                path=contract.CALLBACK_PATH,
                body=b"{}",
                senders={"market": {"k": key.public_key()}},
                consume_nonce=unavailable,
            )

    asyncio.run(run())


def test_sample_packages_match_their_manifest() -> None:
    manifest = _read_json("samples/manifest.json")
    prechecker = ArchivePrechecker(load_settings({"APP_ENV_FILE": os.devnull}).artifacts)
    for name in ("base", "current"):
        entry = manifest[name]
        target = CONTRACT_DIR / "samples" / f"{name}.zip"
        blob = target.read_bytes()
        assert hashlib.sha256(blob).hexdigest() == entry["archive_sha256"]
        assert len(blob) == entry["archive_size_bytes"]
        result = prechecker.inspect(target, expected_repo=manifest["repo"])
        assert result.tree_sha256 == entry["tree_sha256"]
        assert result.version == entry["version"]
        assert [
            {
                "path": member.path,
                "sha256": member.sha256,
                "size_bytes": member.size_bytes,
                "is_text": member.is_text,
                "line_count": member.line_count,
            }
            for member in result.members
        ] == entry["files"]


def test_protocol_limits_match_the_frozen_values() -> None:
    assert contract.MAX_DISPATCH_BYTES == 64 * 1024
    assert contract.MAX_REPORT_BYTES == 1024 * 1024
    assert contract.MAX_HEARTBEAT_BYTES == 16 * 1024
    assert contract.MAX_TIMESTAMP_SKEW_SECONDS == 300
    assert contract.NONCE_TTL_SECONDS == 900
    assert contract.DEFAULT_TOTAL_DEADLINE_SECONDS == 2100
    assert contract.DEFAULT_QUEUE_TIMEOUT_SECONDS == 1800
    assert contract.DEFAULT_EXECUTION_TIMEOUT_SECONDS == 300
    assert contract.DEFAULT_HEARTBEAT_INTERVAL_SECONDS == 15
    assert contract.DEFAULT_HEARTBEAT_STALE_SECONDS == 60


def test_ocr_policy_budget_defaults_and_schema_bounds() -> None:
    policy = contract.OcrPolicy(mode="optional")

    assert policy.max_tokens_budget == 100_000
    schema = contract.OcrPolicy.model_json_schema()["properties"]["max_tokens_budget"]
    assert schema == {
        "default": 100_000,
        "maximum": 200_000,
        "minimum": 10_000,
        "title": "Max Tokens Budget",
        "type": "integer",
    }


@pytest.mark.parametrize("value", [10_000, 30_000, 100_000, 200_000, "100000", 100_000.0])
def test_ocr_policy_budget_accepts_valid_values(value: Any) -> None:
    expected = int(value)
    assert (
        contract.OcrPolicy(mode="optional", max_tokens_budget=value).max_tokens_budget == expected
    )


@pytest.mark.parametrize("value", [9_999, 200_001, 0, -1, 100_000.5, True, False])
def test_ocr_policy_budget_rejects_invalid_values(value: Any) -> None:
    with pytest.raises(ValidationError):
        contract.OcrPolicy(mode="optional", max_tokens_budget=value)


def _completed_report() -> dict[str, Any]:
    return _read_json("examples/review-report-completed.json")


def _check(report: dict[str, Any], check_id: str) -> dict[str, Any]:
    return next(item for item in report["checks"] if item["id"] == check_id)


def _completed_ocr_report() -> dict[str, Any]:
    report = _completed_report()
    ocr = _check(report, "ocr_deep_review")
    ocr.update(status="completed", reason="")
    ocr["evidence"].update(command="review", model="ocr-model", expected_files=2, reviewed_files=2)
    report["coverage"]["skipped"].remove("ocr_deep_review")
    report["coverage"]["completed"].append("ocr_deep_review")
    return report


def _advisory_check_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "future_check_v2",
        "status": "completed",
        "duration_ms": 120,
        "version": "future-check-2.0",
        "reason": "",
        "evidence": {"summary": "bounded"},
    }
    payload.update(overrides)
    return payload


def test_unknown_advisory_check_is_outside_coverage_buckets() -> None:
    report = _completed_report()
    report["advisory_checks"] = [_advisory_check_payload()]

    parsed = contract.ReviewReport.model_validate(report)

    assert parsed.advisory_checks is not None
    assert parsed.advisory_checks[0].id == "future_check_v2"
    coverage = parsed.coverage
    assert coverage is not None
    buckets = (
        coverage.completed
        + coverage.blocked
        + coverage.skipped
        + coverage.degraded
        + coverage.failed
    )
    assert "future_check_v2" not in {item.value for item in buckets}
    assert coverage.complete is True


@pytest.mark.parametrize(
    "changes",
    [
        {"id": ""},
        {"id": "future check"},
        {"status": "completed", "reason": "unexpected_reason"},
        {"status": "degraded", "reason": ""},
        {
            "evidence": {
                "text": "x" * (contract.MAX_ADVISORY_EVIDENCE_TEXT_LENGTH + 1),
            }
        },
        {"evidence": {"a": {"b": {"c": {"d": {"e": "too-deep"}}}}}},
    ],
)
def test_advisory_check_envelope_rejects_invalid_or_unbounded_values(
    changes: dict[str, Any],
) -> None:
    report = _completed_report()
    payload = _advisory_check_payload(**changes)
    report["advisory_checks"] = [payload]

    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(report)


def test_runtime_targets_must_pair_checks_and_match_coverage() -> None:
    report = _completed_report()
    del report["checks"][8]
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(report)
    report = _completed_report()
    report["coverage"]["targets"][0]["checks"]["runtime"] = "failed"
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(report)


def test_meta_only_lives_on_evidence_objects() -> None:
    report = _completed_report()
    report["checks"][0]["meta"] = {"note": "x"}
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(report)
    report = _completed_report()
    _check(report, "static_ast_graph")["evidence"]["static"]["meta"] = {"note": "x"}
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(report)
    report = _completed_report()
    _check(report, "yara_offline")["evidence"]["meta"] = {"note": "short scalar"}
    contract.ReviewReport.model_validate(report)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("partial", True),
        ("budget_exhausted", True),
        ("reviewed_files", 1),
        ("expected_files", 0),
        ("command", None),
    ],
)
def test_completed_ocr_review_requires_a_full_successful_run(field: str, value: Any) -> None:
    report = _completed_ocr_report()
    contract.ReviewReport.model_validate(report)
    _check(report, "ocr_deep_review")["evidence"][field] = value
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(report)


def test_egress_finding_requires_a_denied_event() -> None:
    report = _completed_report()
    report["findings"].append(
        {
            "check_id": "egress_observation",
            "rule_id": "EGRESS001",
            "severity": "info",
            "category": "network",
            "message": "Denied egress.",
            "deterministic": True,
            "event_id": "evt_01",
        }
    )
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(report)
    evidence = _check(report, "egress_observation")["evidence"]
    evidence["events"][0]["allowed"] = False
    evidence["violation_count"] = 1
    contract.ReviewReport.model_validate(report)


def _pyright_check(status: str = "completed") -> dict[str, Any]:
    return {
        "id": "pyright_typecheck",
        "status": status,
        "duration_ms": 1200,
        "version": "pyright-1.1.410",
        "reason": "" if status == "completed" else "pyright_side_check",
        "evidence": {
            "mode": "basic",
            "config_source": "default_basic",
            "venv_mode": "runtime_venv",
            "checked_file_count": 5,
            "error_count": 1,
            "warning_count": 2,
            "information_count": 3,
            "truncated": False,
            "config_warnings": ["strict mode relaxed to basic"],
        },
    }


def _rebuild_coverage_buckets(report: dict[str, Any]) -> None:
    coverage = report["coverage"]
    buckets = {
        "completed": "completed",
        "blocked": "blocked",
        "skipped": "skipped",
        "degraded": "degraded",
        "failed": "failed",
    }
    for key in buckets:
        coverage[key] = list(
            dict.fromkeys(item["id"] for item in report["checks"] if item["status"] == key)
        )
    coverage["complete"] = all(
        item in coverage["completed"] for item in coverage["required_checks"]
    )


def test_pyright_typecheck_evidence_bounds() -> None:
    evidence = contract.PyrightTypecheckEvidence.model_validate(_pyright_check()["evidence"])
    assert evidence.mode == "basic"
    assert evidence.config_source == "default_basic"
    assert evidence.venv_mode == "runtime_venv"

    invalid_updates = [
        {"mode": "ultra"},
        {"config_source": "custom"},
        {"venv_mode": "system_python"},
        {"checked_file_count": -1},
        {"checked_file_count": 5001},
        {"error_count": -1},
        {"error_count": 100001},
        {"warning_count": 100001},
        {"information_count": 100001},
        {"config_warnings": ["w"] * 33},
        {"config_warnings": ["w" * 257]},
        {"config_warnings": ["bad\ncontrol"]},
    ]
    for update in invalid_updates:
        payload = {**_pyright_check()["evidence"], **update}
        with pytest.raises(ValidationError):
            contract.PyrightTypecheckEvidence.model_validate(payload)


def test_pyright_is_advisory_optional_and_not_default_required() -> None:
    assert "pyright_typecheck" in {item.value for item in contract.CheckId}
    assert contract.CheckId.PYRIGHT_TYPECHECK in contract.ADVISORY_OPTIONAL_CHECKS
    assert contract.ADVISORY_OPTIONAL_CHECKS == frozenset({contract.CheckId.PYRIGHT_TYPECHECK})


@pytest.mark.parametrize("status", ["completed", "skipped", "degraded", "failed", "blocked"])
def test_optional_pyright_allows_any_status_without_breaking_completed_report(
    status: str,
) -> None:
    report = _read_json("examples/review-report-completed.json")
    assert "pyright_typecheck" not in report["coverage"]["required_checks"]
    report["checks"].append(_pyright_check(status))
    _rebuild_coverage_buckets(report)
    assert report["coverage"]["complete"] is True

    model = contract.ReviewReport.model_validate(report)
    assert model.status is contract.ReportStatus.COMPLETED
    assert model.coverage is not None
    assert model.coverage.complete is True


@pytest.mark.parametrize("status", ["skipped", "degraded", "failed", "blocked"])
def test_required_pyright_must_still_complete_for_completed_report(status: str) -> None:
    report = _read_json("examples/review-report-completed.json")
    report["coverage"]["required_checks"].append("pyright_typecheck")
    report["checks"].append(_pyright_check(status))
    _rebuild_coverage_buckets(report)
    assert report["coverage"]["complete"] is False
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(report)


def test_pyright_finding_requires_info_and_deterministic() -> None:
    base = _read_json("examples/review-report-completed-pyright-and-framework-dep.json")
    contract.ReviewReport.model_validate(base)

    def _pyright_finding(report: dict[str, Any]) -> dict[str, Any]:
        return next(item for item in report["findings"] if item["check_id"] == "pyright_typecheck")

    for severity in ("low", "warning", "medium", "high", "critical"):
        report = _read_json("examples/review-report-completed-pyright-and-framework-dep.json")
        _pyright_finding(report)["severity"] = severity
        with pytest.raises(ValidationError):
            contract.ReviewReport.model_validate(report)

    report = _read_json("examples/review-report-completed-pyright-and-framework-dep.json")
    _pyright_finding(report)["deterministic"] = False
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(report)

    report = _read_json("examples/review-report-completed-pyright-and-framework-dep.json")
    _pyright_finding(report)["dependency_origin"] = "plugin"
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(report)

    other = _read_json("examples/review-report-completed.json")
    other["findings"].append(
        {
            "check_id": "static_ast_graph",
            "rule_id": "PY000_NOTE",
            "severity": "info",
            "category": "static",
            "message": "Informational static note.",
            "deterministic": True,
        }
    )
    contract.ReviewReport.model_validate(other)
    assert base is not None


def test_osv_counts_defaults_bounds_and_dependency_origin() -> None:
    report = _read_json("examples/review-report-completed.json")
    osv_evidence = dict(_check(report, "osv_dependency")["evidence"])
    for key in (
        "framework_package_count",
        "plugin_package_count",
        "framework_vulnerability_count",
        "plugin_vulnerability_count",
    ):
        osv_evidence.pop(key, None)
    parsed = contract.OsvDependencyEvidence.model_validate(osv_evidence)
    assert parsed.framework_package_count is None
    assert parsed.plugin_package_count is None
    assert parsed.framework_vulnerability_count is None
    assert parsed.plugin_vulnerability_count is None
    for key in (
        "framework_package_count",
        "plugin_package_count",
        "framework_vulnerability_count",
        "plugin_vulnerability_count",
    ):
        assert key not in parsed.model_dump()
        assert key not in parsed.model_dump(mode="json")
    assert contract.OsvDependencyEvidence.model_validate(parsed.model_dump()) == parsed

    for key in (
        "framework_package_count",
        "plugin_package_count",
        "framework_vulnerability_count",
        "plugin_vulnerability_count",
    ):
        positive = {**osv_evidence, key: 12}
        if key in {"framework_vulnerability_count", "plugin_vulnerability_count"}:
            positive["vulnerability_count"] = 12
        assert contract.OsvDependencyEvidence.model_validate(positive)
        for bad in (-1, 5001):
            with pytest.raises(ValidationError):
                contract.OsvDependencyEvidence.model_validate({**osv_evidence, key: bad})

    for bad_counts in (
        {"package_count": 10, "framework_package_count": 8, "plugin_package_count": 5},
        {
            "vulnerability_count": 2,
            "framework_vulnerability_count": 2,
            "plugin_vulnerability_count": 1,
        },
        {
            "vulnerability_count": 3,
            "framework_vulnerability_count": 2,
            "plugin_vulnerability_count": 0,
        },
    ):
        with pytest.raises(ValidationError):
            contract.OsvDependencyEvidence.model_validate({**osv_evidence, **bad_counts})
    dep_base = _read_json("examples/review-report-completed-pyright-and-framework-dep.json")
    finding = next(item for item in dep_base["findings"] if item["check_id"] == "osv_dependency")
    for origin in ("framework", "plugin"):
        variant = {**finding, "dependency_origin": origin}
        model = contract.ReportFinding.model_validate(variant)
        assert model.dependency_origin == origin
        assert model.model_dump()["dependency_origin"] == origin

    without_origin = dict(finding)
    without_origin.pop("dependency_origin", None)
    model = contract.ReportFinding.model_validate(without_origin)
    assert model.dependency_origin is None
    assert "dependency_origin" not in model.model_dump()

    with pytest.raises(ValidationError):
        contract.ReportFinding.model_validate({**finding, "dependency_origin": "runtime"})

    no_target = dict(finding)
    no_target.pop("target", None)
    with pytest.raises(ValidationError):
        contract.ReportFinding.model_validate(no_target)

    non_osv = dict(dep_base["findings"][1])
    non_osv["dependency_origin"] = "framework"
    non_osv["target"] = finding["target"]
    with pytest.raises(ValidationError):
        contract.ReportFinding.model_validate(non_osv)


def test_report_started_at_only_omitted_for_unverified_queue_timeout() -> None:
    completed = _read_json("examples/review-report-completed.json")
    completed.pop("started_at", None)
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(completed)

    qt = _read_json("examples/review-report-failed-queue-timeout.json")
    assert "started_at" not in qt
    model = contract.ReviewReport.model_validate(qt)
    assert model.started_at is None
    assert model.status is contract.ReportStatus.FAILED

    wrong_scope = _read_json("examples/review-report-failed-queue-timeout.json")
    wrong_scope["source_verification"]["scope"] = "full"
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(wrong_scope)

    wrong_error = _read_json("examples/review-report-failed-queue-timeout.json")
    wrong_error["error_code"] = "execution_timeout"
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(wrong_error)

    bad_started = _read_json("examples/review-report-failed-queue-timeout.json")
    bad_started["started_at"] = "2099-01-01T00:00:00Z"
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(bad_started)

    with_started = _read_json("examples/review-report-failed-queue-timeout.json")
    with_started["started_at"] = with_started["completed_at"]
    validated = contract.ReviewReport.model_validate(with_started)
    assert validated.started_at is not None


def test_queue_timeout_unstarted_cross_field_constraints() -> None:
    for name in (
        "review-report-queue-timeout-with-completed-checks.json",
        "review-report-queue-timeout-with-blocked-check.json",
        "review-report-queue-timeout-with-findings.json",
    ):
        with pytest.raises(ValidationError):
            contract.ReviewReport.model_validate(_read_json(f"examples/{name}"))

    wrong_reason = _read_json("examples/review-report-failed-queue-timeout.json")
    wrong_reason["checks"][0]["reason"] = "source_unverified"
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(wrong_reason)

    with_failed_bucket = _read_json("examples/review-report-failed-queue-timeout.json")
    with_failed_bucket["checks"][0]["status"] = "failed"
    with_failed_bucket["checks"][0]["reason"] = "queue_timeout"
    with_failed_bucket["coverage"]["skipped"].remove("archive_verify")
    with_failed_bucket["coverage"]["failed"] = ["archive_verify"]
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(with_failed_bucket)


def test_heartbeat_component_data_updated_at_contract() -> None:
    hb = _read_json("examples/reviewer-heartbeat.json")
    stamps = {f"tool_{i}": "2026-12-25T10:00:00Z" for i in range(16)}
    model = contract.ReviewerHeartbeat.model_validate({**hb, "component_data_updated_at": stamps})
    assert len(model.component_data_updated_at) == 16

    with pytest.raises(ValidationError):
        contract.ReviewerHeartbeat.model_validate(
            {
                **hb,
                "component_data_updated_at": {
                    f"tool_{i}": "2026-12-25T10:00:00Z" for i in range(17)
                },
            }
        )
    for bad_key in ("Bad-Key", "1bad", "tool.name"):
        with pytest.raises(ValidationError):
            contract.ReviewerHeartbeat.model_validate(
                {**hb, "component_data_updated_at": {bad_key: "2026-12-25T10:00:00Z"}}
            )
    with pytest.raises(ValidationError):
        contract.ReviewerHeartbeat.model_validate(
            {**hb, "component_data_updated_at": {"osv": "2026-12-25T10:00:00"}}
        )


def test_osv_attribution_counts_none_default_and_explicit_zero() -> None:
    base = _read_json("examples/review-report-completed.json")
    evidence = dict(_check(base, "osv_dependency")["evidence"])
    for key in (
        "framework_package_count",
        "plugin_package_count",
        "framework_vulnerability_count",
        "plugin_vulnerability_count",
    ):
        evidence.pop(key, None)

    legacy = contract.OsvDependencyEvidence.model_validate(
        {**evidence, "vulnerability_count": 3, "package_count": 40}
    )
    assert legacy.framework_package_count is None
    assert legacy.plugin_package_count is None
    assert legacy.framework_vulnerability_count is None
    assert legacy.plugin_vulnerability_count is None
    assert "framework_vulnerability_count" not in legacy.model_fields_set
    for key in (
        "framework_package_count",
        "plugin_package_count",
        "framework_vulnerability_count",
        "plugin_vulnerability_count",
    ):
        assert key not in legacy.model_dump()
        assert key not in legacy.model_dump(mode="json")
    assert contract.OsvDependencyEvidence.model_validate(legacy.model_dump()) == legacy
    for partial in (
        {"framework_vulnerability_count": 0, "plugin_vulnerability_count": 0},
        {"plugin_vulnerability_count": 0},
        {"framework_vulnerability_count": 0},
    ):
        with pytest.raises(ValidationError):
            contract.OsvDependencyEvidence.model_validate(
                {**evidence, "vulnerability_count": 1, **partial}
            )

    assert (
        contract.OsvDependencyEvidence.model_validate(
            {**evidence, "vulnerability_count": 2, "plugin_vulnerability_count": 2}
        ).plugin_vulnerability_count
        == 2
    )

    with pytest.raises(ValidationError):
        contract.OsvDependencyEvidence.model_validate(
            {
                **evidence,
                "package_count": 5,
                "framework_package_count": 0,
                "plugin_package_count": 6,
            }
        )


def test_official_multi_target_osv_sample_materializes_without_count_issues() -> None:
    from app.artifacts.external_review_evidence import materialize_review_report
    from app.artifacts.policy import parse_review_policy

    payload = _read_json("examples/review-report-completed-pyright-and-framework-dep.json")
    report = contract.ReviewReport.model_validate(payload)
    source = payload["source_verification"]
    request_row = {
        "request_id": payload["request_id"],
        "attempt": payload["attempt"],
        "artifact_id": payload["artifact_id"],
        "policy_version_id": payload["policy_version_id"],
        "source_snapshot": {
            "archive_sha256": source["archive_sha256"],
            "tree_sha256": source["tree_sha256"],
            "size_bytes": source["archive_size_bytes"],
            "base": {
                "artifact_id": "base-artifact",
                "archive_sha256": source["base_archive_sha256"],
                "tree_sha256": source["base_tree_sha256"],
            },
        },
        "target_snapshot": {"full_review_required": False},
    }
    artifact = {
        "id": payload["artifact_id"],
        "archive_sha256": source["archive_sha256"],
        "tree_sha256": source["tree_sha256"],
        "size_bytes": source["archive_size_bytes"],
        "policy_version_id": payload["policy_version_id"],
    }
    policy = parse_review_policy(
        {
            "schema_version": "1",
            "required_stages": [
                "archive_verify",
                "static",
                "yara",
                "runtime",
                "dependency",
                "egress_observation",
                "triage_small_llm",
            ],
            "runtime_targets": [{"astrbot": "4.26.6", "python": "3.12"}],
            "metadata_runtime": {
                "mode": "minimum",
                "astrbot": "4.27.1",
                "python": "3.12",
            },
            "limits": {
                "cpu": 1,
                "memory_mb": 768,
                "pids": 128,
                "timeout_seconds": 120,
            },
            "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
            "llm": {"enabled": False},
            "malware": {"clamav": False, "yara_ruleset": "astrbot-2026.12"},
            "dependency": {"enabled": True},
            "egress_observation": {"enabled": True},
            "routing": {"auto_approve": True},
        }
    )
    minimum_target = next(
        item["target"]
        for item in payload["checks"]
        if item["id"] == "runtime" and item["target"]["role"] == "minimum"
    )
    evidence = materialize_review_report(
        report=report,
        request_row=request_row,
        artifact=artifact,
        policy=policy,
        artifact_files=[
            {"id": "file-main", "path": "main.py", "sha256": "1" * 64, "line_count": 50}
        ],
        precheck_selection_data={
            "astrbot": "4.27.1",
            "python": "3.12",
            "image_digest": minimum_target.get("image_digest", ""),
        },
    )
    assert not [
        issue
        for issue in evidence.verification_issues
        if "osv_" in issue or issue.startswith("dependency:")
    ]
    assert evidence.verification_issues == []
    dep_runs = [run for run in evidence.runs if run["type"] == "dependency"]
    assert len(dep_runs) == 3
    for run in dep_runs:
        assert run["status"] == "succeeded"
        assert run["coverage"]["outcome"] == "completed"
        assert run["coverage"]["complete"] is True
        assert run["error_code"] != "osv_vulnerability_count_mismatch"
        assert "integrity_error" not in run["coverage"]


def _deep_update(target: dict[str, Any], patch: Mapping[str, Any]) -> None:
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), dict):
            _deep_update(target[key], value)
        else:
            target[key] = value


@pytest.mark.parametrize(
    ("check_id", "evidence_patch"),
    [
        ("archive_verify", {"scope": "full"}),
        ("archive_verify", {"archive_sha256": "3" * 64}),
        ("archive_verify", {"tree_sha256": "4" * 64}),
        ("archive_verify", {"base_archive_sha256": "5" * 64}),
        ("archive_verify", {"base_tree_sha256": "6" * 64}),
        ("archive_verify", {"changed_path_count": 1}),
        ("archive_verify", {"changed_paths": ["main.py"]}),
        ("runtime", {"install": "passed"}),
        ("runtime", {"smoke": "passed"}),
        ("runtime", {"network": "passed"}),
        ("runtime", {"network": "unknown"}),
        ("runtime", {"network": "failed"}),
        ("runtime", {"violation_count": 1}),
        ("runtime", {"sbom_sha256": "3" * 64}),
        ("static_ast_graph", {"static": {"scanned_file_count": 4}}),
        ("static_ast_graph", {"static": {"finding_count": 2}}),
        ("static_ast_graph", {"import_graph": {"complete": True}}),
        ("static_ast_graph", {"import_graph": {"node_count": 1}}),
        ("static_ast_graph", {"import_graph": {"edge_count": 1}}),
        ("static_ast_graph", {"import_graph": {"reachable_path_count": 1}}),
        ("static_ast_graph", {"import_graph": {"unreachable_path_count": 1}}),
        ("yara_offline", {"scanned_file_count": 4}),
        ("yara_offline", {"match_count": 1}),
        ("osv_dependency", {"sbom_sha256": "3" * 64}),
        ("osv_dependency", {"package_count": 42}),
        ("osv_dependency", {"vulnerability_count": 1}),
        ("osv_dependency", {"denied_license_count": 1}),
        ("osv_dependency", {"dependency_conflict_count": 1}),
        ("osv_dependency", {"direct_url_count": 1}),
        ("osv_dependency", {"vcs_count": 1}),
        ("osv_dependency", {"package_count": 10, "framework_package_count": 2}),
        (
            "osv_dependency",
            {
                "vulnerability_count": 2,
                "framework_vulnerability_count": 1,
                "plugin_vulnerability_count": 1,
            },
        ),
        ("egress_observation", {"observed_domain_count": 1}),
        ("egress_observation", {"event_count": 1}),
        ("egress_observation", {"event_count": 2, "violation_count": 1}),
        (
            "egress_observation",
            {
                "event_count": 1,
                "events": [
                    {
                        "event_id": "ev-unstarted-1",
                        "phase": "install",
                        "host": "pypi.org",
                        "port": 443,
                        "protocol": "tcp",
                        "allowed": True,
                        "observed_at": "2026-12-19T03:00:00Z",
                    }
                ],
            },
        ),
        ("triage_small_llm", {"input_tokens": 1}),
        ("triage_small_llm", {"output_tokens": 1}),
        ("triage_small_llm", {"cost_microusd": 1}),
    ],
)
def test_unstarted_queue_timeout_rejects_executed_internal_evidence(
    check_id: str, evidence_patch: dict[str, Any]
) -> None:
    payload = _read_json("examples/review-report-failed-queue-timeout.json")
    matched = False
    for check in payload["checks"]:
        if check["id"] == check_id:
            _deep_update(check["evidence"], evidence_patch)
            matched = True
            break
    assert matched
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(payload)


@pytest.mark.parametrize(
    "evidence_patch",
    [
        {},
        {"expected_files": 3, "partial": False, "budget_exhausted": False},
        {"checked_file_count": 1},
        {"error_count": 1},
        {"warning_count": 1},
        {"information_count": 1},
    ],
)
def test_unstarted_queue_timeout_pyright_evidence_must_be_unexecuted(
    evidence_patch: dict[str, Any],
) -> None:
    base = _read_json("examples/review-report-failed-queue-timeout.json")
    pyright_check = {
        "id": "pyright_typecheck",
        "status": "skipped",
        "duration_ms": 0,
        "version": "not-executed",
        "reason": "queue_timeout",
        "evidence": evidence_patch,
    }
    payload = copy.deepcopy(base)
    payload["checks"].append(pyright_check)
    payload["coverage"]["skipped"].append("pyright_typecheck")
    if evidence_patch:
        with pytest.raises(ValidationError):
            contract.ReviewReport.model_validate(payload)
    else:
        assert contract.ReviewReport.model_validate(payload)


@pytest.mark.parametrize(
    "evidence_patch",
    [
        {},
        {"model": "ocr-model", "prompt_version": "ocr-v1", "expected_files": 4},
        {"command": "scan"},
        {"command": "review"},
        {"reviewed_files": 1},
        {"input_tokens": 1},
        {"output_tokens": 1},
        {"cost_microusd": 1},
        {"files_reviewed": 1},
        {"missing_files": ["main.py"]},
    ],
)
def test_unstarted_queue_timeout_ocr_evidence_must_be_unexecuted(
    evidence_patch: dict[str, Any],
) -> None:
    base = _read_json("examples/review-report-failed-queue-timeout.json")
    ocr_check = {
        "id": "ocr_deep_review",
        "status": "skipped",
        "duration_ms": 0,
        "version": "not-executed",
        "reason": "queue_timeout",
        "evidence": evidence_patch,
    }
    payload = copy.deepcopy(base)
    payload["checks"].append(ocr_check)
    payload["coverage"]["skipped"].append("ocr_deep_review")
    valid = not any(
        key in evidence_patch
        for key in (
            "command",
            "reviewed_files",
            "input_tokens",
            "output_tokens",
            "cost_microusd",
            "files_reviewed",
            "missing_files",
        )
    )
    if valid:
        assert contract.ReviewReport.model_validate(payload)
    else:
        with pytest.raises(ValidationError):
            contract.ReviewReport.model_validate(payload)


def test_official_queue_timeout_sample_uses_skipped_runtime_network() -> None:
    payload = _read_json("examples/review-report-failed-queue-timeout.json")
    report = contract.ReviewReport.model_validate(payload)
    assert report.started_at is None
    checks = report.checks
    assert checks is not None
    runtime_checks = [check for check in checks if check.id is contract.CheckId.RUNTIME]
    assert runtime_checks
    for check in runtime_checks:
        assert check.evidence.network == "skipped"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("archive_sha256", "1" * 64),
        ("tree_sha256", "2" * 64),
        ("archive_size_bytes", 0),
        ("archive_size_bytes", 4096),
        ("base_archive_sha256", "3" * 64),
        ("base_tree_sha256", "4" * 64),
    ],
)
def test_p2_r01_unstarted_queue_timeout_source_verification_unmeasured(
    field: str, value: Any
) -> None:
    payload = _read_json("examples/review-report-failed-queue-timeout.json")
    payload["source_verification"][field] = value
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(payload)


@pytest.mark.parametrize("size_bytes", [0, 128])
def test_p2_r01_unstarted_queue_timeout_archive_size_must_be_none(
    size_bytes: int,
) -> None:
    payload = _read_json("examples/review-report-failed-queue-timeout.json")
    for check in payload["checks"]:
        if check["id"] == "archive_verify":
            check["evidence"]["archive_size_bytes"] = size_bytes
            break
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(payload)


@pytest.mark.parametrize(
    "check_id",
    [
        "archive_verify",
        "static_ast_graph",
        "yara_offline",
        "runtime",
        "osv_dependency",
        "egress_observation",
        "triage_small_llm",
    ],
)
def test_p2_r01_unstarted_queue_timeout_duration_must_be_zero(check_id: str) -> None:
    payload = _read_json("examples/review-report-failed-queue-timeout.json")
    matched = False
    for check in payload["checks"]:
        if check["id"] == check_id:
            check["duration_ms"] = 1
            matched = True
            break
    assert matched
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(payload)


@pytest.mark.parametrize(
    ("check_id", "evidence_patch"),
    [
        ("triage_small_llm", {"truncated": True}),
        ("ocr_deep_review", {"partial": True}),
        ("ocr_deep_review", {"budget_exhausted": True}),
        ("pyright_typecheck", {"truncated": True}),
    ],
)
def test_p2_r01_unstarted_queue_timeout_flags_must_be_false(
    check_id: str, evidence_patch: dict[str, Any]
) -> None:
    payload = _read_json("examples/review-report-failed-queue-timeout.json")
    found = False
    for check in payload["checks"]:
        if check["id"] == check_id:
            check["evidence"].update(evidence_patch)
            found = True
            break
    if not found:
        payload["checks"].append(
            {
                "id": check_id,
                "status": "skipped",
                "duration_ms": 0,
                "version": "not-executed",
                "reason": "queue_timeout",
                "evidence": dict(evidence_patch),
            }
        )
        payload["coverage"]["skipped"].append(check_id)
    with pytest.raises(ValidationError):
        contract.ReviewReport.model_validate(payload)


def test_p2_r01_unstarted_queue_timeout_allows_explicit_false_flags() -> None:
    payload = _read_json("examples/review-report-failed-queue-timeout.json")
    assert contract.ReviewReport.model_validate(payload).started_at is None

    pyright_check = {
        "id": "pyright_typecheck",
        "status": "skipped",
        "duration_ms": 0,
        "version": "not-executed",
        "reason": "queue_timeout",
        "evidence": {"truncated": False},
    }
    ocr_check = {
        "id": "ocr_deep_review",
        "status": "skipped",
        "duration_ms": 0,
        "version": "not-executed",
        "reason": "queue_timeout",
        "evidence": {
            "model": "ocr-model",
            "prompt_version": "ocr-v1",
            "expected_files": 4,
            "partial": False,
            "budget_exhausted": False,
        },
    }
    with_extra = copy.deepcopy(payload)
    with_extra["checks"].extend([pyright_check, ocr_check])
    with_extra["coverage"]["skipped"].extend(["pyright_typecheck", "ocr_deep_review"])
    assert contract.ReviewReport.model_validate(with_extra).started_at is None
