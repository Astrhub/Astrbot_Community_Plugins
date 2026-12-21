"""The External Review Protocol v1.2 contract directory must stay identical to the wire models."""

from __future__ import annotations

import asyncio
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
    spec.loader.exec_module(module)
    return module


def _read_json(relative: str) -> Any:
    return json.loads((CONTRACT_DIR / relative).read_text(encoding="utf-8"))


def _key_ring(vectors: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    ring: dict[str, dict[str, Any]] = {}
    for name, sender in vectors["senders"].items():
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
