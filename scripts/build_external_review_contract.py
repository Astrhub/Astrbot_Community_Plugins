"""Generate the External Review Protocol v1.2 contract directory from the wire models.

Usage from the repository root:
    uv run --project apps/api python scripts/build_external_review_contract.py
    uv run --project apps/api python scripts/build_external_review_contract.py --check

The wire models in apps/api/app/artifacts/external_review_contract.py are the only source of
truth. This script derives the JSON Schema files, sample payloads, signing vectors and the
minimal sample packages from them, and records every file of the directory in manifest.json.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO_ROOT = Path(__file__).resolve().parents[1]
API_ROOT = REPO_ROOT / "apps" / "api"
sys.path.insert(0, str(API_ROOT))

from app.artifacts import external_review_contract as contract  # noqa: E402
from app.artifacts import external_review_signing as signing  # noqa: E402
from app.artifacts.archive import ArchivePrechecker, PrecheckResult  # noqa: E402
from app.config import load_settings  # noqa: E402

CONTRACT_DIR = (
    REPO_ROOT / "docs" / "contracts" / "external-review" / contract.CONTRACT_RELEASE
)

# Public test vectors only. These fixed seeds are published with the contract and must never
# be deployed as signing keys.
SEEDS = {
    "market": "85a6dd06749cb959d5a2243f8ce00cf1b422855f5187ef60a1cd3a118c3c4a8f",
    "reviewer": "32ef34efd5e23b29d10ba56fe2b53e46152999385cd1cd4dbecfef49efac4b3f",
    "unregistered": "002c810dc9f3f882252b5376764af6eed7617bd2c982e2e8c78f05024daf1088",
}
SENDERS = {"market": "market", "reviewer": "reviewer-lab-1", "unregistered": "stranger"}
KEY_IDS = {
    "market": "market-2026-01",
    "reviewer": "reviewer-2026-01",
    "unregistered": "stranger-2026-01",
}
VECTOR_TIMESTAMP = "1760000000"
REQUEST_ID = "xrv_01JC8Z3K7Q4M2X9B6T5W8R1V7E"
ARTIFACT_ID = "artifact_01JC8Z3K7Q4M2X9B6T5W8R1V7E"
POLICY_VERSION_ID = "policy_2026_12_external_v1"
EXTERNAL_JOB_ID = "job_01JCA0Q5V3W8R2M7X4B9T6K1D"

SAMPLE_NAME = "astrbot_plugin_contract_sample"
SAMPLE_REPO = "https://github.com/astrbot-samples/astrbot_plugin_contract_sample"
SAMPLE_DEADLINE = "2026-12-19T03:35:00+00:00"
SAMPLE_QUEUED_AT = "2026-12-19T03:00:00+00:00"
SAMPLE_STARTED_AT = "2026-12-19T03:04:10+00:00"
SAMPLE_HEARTBEAT_AT = "2026-12-19T03:05:40+00:00"
SAMPLE_COMPLETED_AT = "2026-12-19T03:06:05+00:00"
SAMPLE_IMAGE_DIGEST = "sha256:" + "ab" * 32
SAMPLE_SBOM_SHA256 = "3c" * 32
SAMPLE_ADVISORY_SHA256 = "5e" * 32
SAMPLE_RULESET_SHA256 = "7a" * 32

FIXED_TARGET = {
    "name": "runtime:4.26.6:python-3.12",
    "role": "fixed",
    "astrbot": "4.26.6",
    "python": "3.12",
    "astrbot_commit": "5d10e0d428b41308cc63215db00359c61ee17195",
}
MINIMUM_TARGET = {
    "name": "runtime:minimum",
    "role": "minimum",
    "astrbot": "4.27.1",
    "python": "3.12",
    "image_digest": SAMPLE_IMAGE_DIGEST,
}
SHADOW_TARGET = {
    "name": "runtime:shadow",
    "role": "shadow",
    "astrbot": "4.27.1",
    "python": "3.12",
    "image_digest": SAMPLE_IMAGE_DIGEST,
}
REQUIRED_CHECKS = [
    "archive_verify",
    "static_ast_graph",
    "yara_offline",
    "runtime",
    "osv_dependency",
    "egress_observation",
    "triage_small_llm",
]


def json_bytes(value: Any, *, sort_keys: bool = False) -> bytes:
    return (
        json.dumps(value, indent=2, ensure_ascii=False, sort_keys=sort_keys) + "\n"
    ).encode("utf-8")


def private_key(name: str) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(SEEDS[name]))


def public_key_hex(name: str) -> str:
    return signing.public_bytes(private_key(name).public_key()).hex()


def sample_members(version: str, main_source: str) -> list[tuple[str, str]]:
    metadata = "\n".join(
        [
            f"name: {SAMPLE_NAME}",
            "display_name: Contract Sample",
            "desc: Minimal package for External Review Protocol samples.",
            f"version: {version}",
            "author: Astrhub Samples",
            f"repo: {SAMPLE_REPO}",
            "astrbot_version: '>=4.26.0'",
            "",
        ]
    )
    return [
        ("README.md", "# Contract Sample\n\nMinimal package for protocol samples.\n"),
        ("main.py", main_source),
        ("metadata.yaml", metadata),
        ("requirements.txt", "requests>=2.31\n"),
    ]


def build_zip(members: list[tuple[str, str]]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for path, content in sorted(members):
            info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            # ZipInfo records the platform of the writer by default; pin it so the bytes match
            # whether the script runs on Windows or Linux.
            info.create_system = 3
            info.external_attr = 0o644 << 16
            archive.writestr(info, content.encode("utf-8"))
    return output.getvalue()


def inspect(archive: bytes, expected_repo: str) -> PrecheckResult:
    settings = load_settings({"APP_ENV_FILE": os.devnull})
    prechecker = ArchivePrechecker(settings.artifacts)
    with tempfile.TemporaryDirectory(prefix="contract-sample-") as directory:
        target = Path(directory) / "sample.zip"
        target.write_bytes(archive)
        return prechecker.inspect(target, expected_repo=expected_repo)


def sample_entry(name: str, archive: bytes, expected_repo: str) -> dict[str, Any]:
    result = inspect(archive, expected_repo)
    return {
        "file": f"samples/{name}.zip",
        "version": result.version,
        "normalized_version": result.normalized_version,
        "archive_sha256": hashlib.sha256(archive).hexdigest(),
        "archive_size_bytes": len(archive),
        "tree_sha256": result.tree_sha256,
        "metadata_warnings": list(result.warnings),
        "files": [
            {
                "path": member.path,
                "sha256": member.sha256,
                "size_bytes": member.size_bytes,
                "is_text": member.is_text,
                "line_count": member.line_count,
            }
            for member in result.members
        ],
    }


def build_samples() -> tuple[dict[str, bytes], dict[str, Any]]:
    base = build_zip(
        sample_members(
            "v1.0.0",
            "from astrbot.api.star import Context\n\n\ndef greet():\n    return 'hello'\n",
        )
    )
    current = build_zip(
        sample_members(
            "v1.1.0",
            "from astrbot.api.star import Context\n\n\ndef greet():\n    return 'hi'\n",
        )
    )
    blobs = {"samples/base.zip": base, "samples/current.zip": current}
    manifest = {
        "description": (
            "Minimal packages without real plugin data. Archives are stored uncompressed with "
            "fixed timestamps so their bytes, digests and tree digests are reproducible."
        ),
        "plugin_name": SAMPLE_NAME,
        "repo": SAMPLE_REPO,
        "base": sample_entry("base", base, SAMPLE_REPO),
        "current": sample_entry("current", current, SAMPLE_REPO),
    }
    return blobs, manifest


def source_spec(entry: dict[str, Any], *, base: bool = False) -> dict[str, Any]:
    source: dict[str, Any] = {
        "type": "market_archive",
        "download_path": contract.archive_download_path(
            REQUEST_ID, entry["archive_sha256"]
        ),
        "archive_sha256": entry["archive_sha256"],
        "tree_sha256": entry["tree_sha256"],
        "archive_size_bytes": entry["archive_size_bytes"],
    }
    if base:
        source["artifact_id"] = "artifact_01JC8YQ2P5R8T1W4B7C0D3F6A9"
        source["version"] = entry["version"]
    return source


def example_request(
    samples: dict[str, Any], *, with_base: bool = True
) -> dict[str, Any]:
    current = samples["current"]
    request = contract.ReviewRequest(
        schema_version="1.2",
        request_id=REQUEST_ID,
        attempt=1,
        artifact_id=ARTIFACT_ID,
        policy_version_id=POLICY_VERSION_ID,
        plugin_id=SAMPLE_NAME,
        version=current["version"],
        normalized_version=current["normalized_version"],
        origin_kind="git_release",
        metadata=contract.PluginMetadata(
            name=SAMPLE_NAME,
            display_name="Contract Sample",
            desc="Minimal package for External Review Protocol samples.",
            version=current["version"],
            author="Astrhub Samples",
            repo=SAMPLE_REPO,
            astrbot_version=">=4.26.0",
            tags=("sample",),
            category="utility",
        ),
        technical_context=contract.TechnicalContext(
            runtime_targets=(
                contract.RuntimeTargetRef(**FIXED_TARGET),
                contract.RuntimeTargetRef(**MINIMUM_TARGET),
                contract.RuntimeTargetRef(**SHADOW_TARGET),
            ),
            runtime_selection=contract.RuntimeSelection(
                mode="minimum",
                constraint=">=4.26.0",
                baseline="4.26.6",
                reason="minimum",
            ),
            required_checks=tuple(contract.CheckId(item) for item in REQUIRED_CHECKS),
            full_review_required=False,
            allowed_categories=("utility", "integration", "other"),
            ocr_policy=contract.OcrPolicy(mode="optional"),
            egress_observation=contract.EgressObservationPolicy(
                enabled=True, install_profile="pypi-only-v1"
            ),
            declared_egress_domains=("api.example.com",),
            time_limits=contract.TimeLimits(deadline_at=SAMPLE_DEADLINE),
        ),
        callback_url=f"https://market.example.test{contract.CALLBACK_PATH}",
        source=contract.ArchiveSource(**source_spec(current)),
        base_source=(
            contract.BaseArchiveSource(**source_spec(samples["base"], base=True))
            if with_base
            else None
        ),
    )
    return request.model_dump(mode="json")


def example_accepted() -> dict[str, Any]:
    return contract.ReviewRequestAccepted(
        schema_version="1.2",
        request_id=REQUEST_ID,
        attempt=1,
        external_job_id=EXTERNAL_JOB_ID,
        status="queued",
        accepted_at=SAMPLE_QUEUED_AT,
        deadline_at=SAMPLE_DEADLINE,
        queue_position=3,
    ).model_dump(mode="json")


def runtime_check(target: dict[str, Any]) -> dict[str, Any]:
    return contract.RuntimeCheck(
        id="runtime",
        status="completed",
        duration_ms=95_000,
        version="probe-1.4.0",
        target=contract.RuntimeTargetRef(**target),
        evidence=contract.RuntimeEvidence(
            astrbot_version=target["astrbot"],
            python_version=target["python"],
            resolved_python_version="3.12.3",
            container_image_digest=SAMPLE_IMAGE_DIGEST,
            astrbot_commit=target.get("astrbot_commit", ""),
            install="passed",
            smoke="passed",
            network="passed",
            install_profile="pypi-only-v1",
            violation_count=0,
            sbom_sha256=SAMPLE_SBOM_SHA256,
            meta={"worker": "sandbox-a"},
        ),
    ).model_dump(mode="json")


def dependency_check(target: dict[str, Any]) -> dict[str, Any]:
    return contract.OsvDependencyCheck(
        id="osv_dependency",
        status="completed",
        duration_ms=4_200,
        version="osv-audit-0.9.2",
        target=contract.RuntimeTargetRef(**target),
        evidence=contract.OsvDependencyEvidence(
            astrbot_version=target["astrbot"],
            python_version=target["python"],
            advisory_source="osv-ecosystems-2026-12-19",
            advisory_generated_at="2026-12-19T02:00:00+00:00",
            advisory_sha256=SAMPLE_ADVISORY_SHA256,
            sbom_sha256=SAMPLE_SBOM_SHA256,
            package_count=212,
        ),
    ).model_dump(mode="json")


def skipped_check(
    check_id: str,
    target: dict[str, Any] | None = None,
    *,
    reason: str = "source_unverified",
) -> dict[str, Any]:
    """Build a check result that was skipped without executing its tool."""

    check: dict[str, Any] = {
        "id": check_id,
        "status": "skipped",
        "duration_ms": 0,
        "version": "not-executed",
        "reason": reason,
    }
    if check_id == "archive_verify":
        check["evidence"] = {"scope": "unverified"}
    elif check_id == "static_ast_graph":
        check["evidence"] = {
            "static": {"ruleset_version": "py-rules-v3"},
            "import_graph": {"tool_version": "import-graph-v2"},
        }
    elif check_id == "egress_observation":
        check["evidence"] = {"install_profile": "pypi-only-v1", "events": []}
    elif check_id in contract.PER_TARGET_CHECKS:
        check["target"] = target
        if check_id == "runtime":
            check["evidence"] = {
                "install": "skipped",
                "smoke": "skipped",
                "network": "skipped",
            }
        else:
            check["evidence"] = {}
    elif check_id in {
        "yara_offline",
        "triage_small_llm",
        "ocr_deep_review",
        "pyright_typecheck",
    }:
        check["evidence"] = {}
    return check


def report_shell(status: str, sequence: int) -> dict[str, Any]:
    return {
        "schema_version": "1.2",
        "request_id": REQUEST_ID,
        "attempt": 1,
        "artifact_id": ARTIFACT_ID,
        "policy_version_id": POLICY_VERSION_ID,
        "archive_sha256": "f" * 64,
        "sequence": sequence,
        "status": status,
        "engine": {
            "name": "astrbot-external-reviewer",
            "version": "1.2.0",
            "snapshot": {"meta": {"image": "reviewer-1.2.0", "build": "20261219"}},
        },
    }


def example_reports(samples: dict[str, Any]) -> dict[str, dict[str, Any]]:
    current = samples["current"]
    base = samples["base"]
    targets = (FIXED_TARGET, MINIMUM_TARGET, SHADOW_TARGET)

    queued = {
        **report_shell("queued", 1),
        "archive_sha256": current["archive_sha256"],
        "progress": {
            "phase": "queued",
            "queue_position": 3,
            "queued_at": SAMPLE_QUEUED_AT,
            "last_heartbeat_at": SAMPLE_HEARTBEAT_AT,
        },
    }
    running = {
        **report_shell("in_progress", 2),
        "archive_sha256": current["archive_sha256"],
        "progress": {
            "phase": "running",
            "queued_at": SAMPLE_QUEUED_AT,
            "started_at": SAMPLE_STARTED_AT,
            "last_heartbeat_at": SAMPLE_HEARTBEAT_AT,
        },
    }

    checks = [
        contract.ArchiveVerifyCheck(
            id="archive_verify",
            status="completed",
            duration_ms=180,
            version="archive-verify-1.0.0",
            evidence=contract.ArchiveVerifyEvidence(
                scope="incremental",
                archive_sha256=current["archive_sha256"],
                tree_sha256=current["tree_sha256"],
                archive_size_bytes=current["archive_size_bytes"],
                base_archive_sha256=base["archive_sha256"],
                base_tree_sha256=base["tree_sha256"],
                changed_path_count=2,
                changed_paths=("main.py", "metadata.yaml"),
            ),
        ).model_dump(mode="json"),
        contract.StaticAstGraphCheck(
            id="static_ast_graph",
            status="completed",
            duration_ms=950,
            version="static-rules-v3",
            evidence=contract.StaticAstGraphEvidence(
                static=contract.StaticEvidence(
                    ruleset_version="py-rules-v3",
                    scanned_file_count=len(current["files"]),
                    finding_count=0,
                    entrypoints=("main.py",),
                ),
                import_graph=contract.ImportGraphEvidence(
                    tool_version="import-graph-v2",
                    complete=True,
                    node_count=6,
                    edge_count=5,
                    reachable_path_count=2,
                    entrypoints=("main.py",),
                ),
            ),
        ).model_dump(mode="json"),
        contract.YaraOfflineCheck(
            id="yara_offline",
            status="completed",
            duration_ms=320,
            version="yara-4.5.4",
            evidence=contract.YaraOfflineEvidence(
                ruleset_version="astrbot-2026.12",
                ruleset_sha256=SAMPLE_RULESET_SHA256,
                ruleset_activated_at="2026-12-01T00:00:00+00:00",
                scanned_file_count=len(current["files"]),
            ),
        ).model_dump(mode="json"),
        *(runtime_check(target) for target in targets),
        *(dependency_check(target) for target in targets),
        contract.EgressObservationCheck(
            id="egress_observation",
            status="completed",
            duration_ms=2_100,
            version="netobserve-0.3.1",
            evidence=contract.EgressObservationEvidence(
                install_profile="pypi-only-v1",
                observed_domain_count=2,
                event_count=2,
                events=(
                    contract.EgressEvent(
                        event_id="evt_01",
                        phase="install",
                        host="pypi.org",
                        port=443,
                        protocol="tcp",
                        allowed=True,
                        observed_at=SAMPLE_STARTED_AT,
                    ),
                    contract.EgressEvent(
                        event_id="evt_02",
                        phase="install",
                        host="files.pythonhosted.org",
                        port=443,
                        protocol="tcp",
                        allowed=True,
                        observed_at=SAMPLE_STARTED_AT,
                    ),
                ),
            ),
        ).model_dump(mode="json"),
        contract.TriageSmallLlmCheck(
            id="triage_small_llm",
            status="completed",
            duration_ms=5_400,
            version="triage-v2",
            evidence=contract.TriageSmallLlmEvidence(
                model="small-review-model",
                prompt_version="triage-prompt-v2",
                input_tokens=4_120,
                output_tokens=310,
                cost_microusd=120,
            ),
        ).model_dump(mode="json"),
        contract.OcrDeepReviewCheck(
            id="ocr_deep_review",
            status="skipped",
            duration_ms=0,
            reason="ocr_not_warranted",
            version="not-executed",
            evidence={},
        ).model_dump(mode="json"),
    ]
    findings = [
        contract.ReportFinding(
            check_id="triage_small_llm",
            rule_id="LLM_TRIAGE",
            severity="info",
            category="summary",
            message="No risky behavior was found in the reviewed files.",
            evidence_excerpt="import astrbot.api.star only",
            deterministic=False,
            confidence=0.98,
        ).model_dump(mode="json"),
    ]
    coverage = contract.ReportCoverage(
        required_checks=tuple(contract.CheckId(item) for item in REQUIRED_CHECKS),
        completed=tuple(contract.CheckId(item) for item in REQUIRED_CHECKS),
        skipped=(contract.CheckId.OCR_DEEP_REVIEW,),
        complete=True,
        targets=tuple(
            contract.TargetCoverage(
                target=contract.RuntimeTargetRef(**target),
                checks={
                    contract.CheckId.RUNTIME: contract.CheckStatus.COMPLETED,
                    contract.CheckId.OSV_DEPENDENCY: contract.CheckStatus.COMPLETED,
                },
            )
            for target in targets
        ),
    ).model_dump(mode="json")
    verdict = {
        "started_at": SAMPLE_STARTED_AT,
        "completed_at": SAMPLE_COMPLETED_AT,
        "source_verification": {
            "archive_sha256": current["archive_sha256"],
            "tree_sha256": current["tree_sha256"],
            "archive_size_bytes": current["archive_size_bytes"],
            "base_archive_sha256": base["archive_sha256"],
            "base_tree_sha256": base["tree_sha256"],
            "scope": "incremental",
        },
        "checks": checks,
        "coverage": coverage,
        "findings": findings,
        "suggested_category": "utility",
        "risk_level": "low",
        "recommendation": "manual_review",
        "summary": "main.py and metadata.yaml changed; no deterministic findings were reported.",
        "key_points": (
            "main.py and metadata.yaml changed.",
            "No malware or dependency findings.",
        ),
    }
    completed = {
        **report_shell("completed", 3),
        "archive_sha256": current["archive_sha256"],
        **verdict,
    }

    degraded = copy.deepcopy(completed)
    degraded["status"] = "degraded"
    degraded["error_code"] = "llm_unavailable"
    degraded["checks"] = [
        (
            {**check, "status": "degraded", "reason": "llm_unavailable"}
            if check["id"] == "triage_small_llm"
            else check
        )
        for check in degraded["checks"]
    ]
    degraded["findings"] = [
        finding
        for finding in degraded["findings"]
        if finding["check_id"] != "triage_small_llm"
    ]
    degraded["coverage"] = {
        **degraded["coverage"],
        "completed": [item for item in REQUIRED_CHECKS if item != "triage_small_llm"],
        "degraded": ["triage_small_llm"],
        "complete": False,
    }
    degraded["summary"] = (
        "Model triage was unavailable; deterministic checks completed."
    )

    failed_checks: list[dict[str, Any]] = [
        {
            "id": "archive_verify",
            "status": "failed",
            "duration_ms": 120,
            "version": "archive-verify-1.0.0",
            "reason": "source_digest_mismatch",
            "evidence": {
                "scope": "unverified",
                "archive_sha256": "cd" * 32,
            },
        },
    ]
    for check_id in REQUIRED_CHECKS[1:]:
        if check_id in contract.PER_TARGET_CHECKS:
            failed_checks.extend(skipped_check(check_id, target) for target in targets)
        else:
            failed_checks.append(skipped_check(check_id))
    failed = {
        **report_shell("failed", 2),
        "archive_sha256": current["archive_sha256"],
        "error_code": "source_digest_mismatch",
        "started_at": SAMPLE_STARTED_AT,
        "completed_at": SAMPLE_COMPLETED_AT,
        "source_verification": {
            "archive_sha256": "cd" * 32,
            "archive_size_bytes": current["archive_size_bytes"],
            "scope": "unverified",
        },
        "checks": failed_checks,
        "coverage": {
            "required_checks": REQUIRED_CHECKS,
            "failed": ["archive_verify"],
            "skipped": REQUIRED_CHECKS[1:],
            "complete": False,
            "targets": tuple(
                {
                    "target": target,
                    "checks": {"runtime": "skipped", "osv_dependency": "skipped"},
                }
                for target in targets
            ),
        },
        "findings": [],
        "suggested_category": "utility",
        "risk_level": "high",
        "recommendation": "manual_review",
        "summary": "The downloaded package does not match the dispatched digest.",
        "key_points": ("Archive digest mismatch; no check was executed.",),
    }
    return {
        "queued": queued,
        "in-progress": running,
        "completed": completed,
        "degraded": degraded,
        "failed": failed,
    }


def example_heartbeat() -> dict[str, Any]:
    return contract.ReviewerHeartbeat(
        schema_version="1.2",
        reviewer_id="reviewer-lab-1",
        instance_id="reviewer-lab-1-a",
        heartbeat_id="hb_01JCA0Q5V3W8R2M7X4B9T6K1D",
        sampled_at=SAMPLE_HEARTBEAT_AT,
        capacity=1,
        active_count=1,
        queue_length=3,
        tool_versions={"static": "py-rules-v3", "yara": "astrbot-2026.12"},
        ready=True,
        ruleset_updated_at="2026-12-01T00:00:00+00:00",
        component_data_updated_at={
            "yara_offline": "2026-12-19T02:50:00+00:00",
            "osv_dependency": "2026-12-19T02:00:00+00:00",
        },
    ).model_dump(mode="json")


def pyright_check(status: str = "completed", reason: str = "") -> dict[str, Any]:
    return contract.PyrightTypecheckCheck(
        id="pyright_typecheck",
        status=status,
        duration_ms=2_800 if status == "completed" else 30_000,
        version="pyright-1.1.410",
        reason=reason,
        evidence=contract.PyrightTypecheckEvidence(
            mode="basic",
            config_source="default_basic",
            venv_mode="runtime_venv",
            checked_file_count=3,
            error_count=0,
            warning_count=0,
            information_count=1,
            truncated=False,
            config_warnings=(),
        ),
    ).model_dump(mode="json")


def pyright_finding() -> dict[str, Any]:
    return contract.ReportFinding(
        check_id="pyright_typecheck",
        rule_id="reportGeneralTypeIssues",
        severity="info",
        category="typecheck",
        message="Optional type side check reported an informational item.",
        suggestion="Review the type annotation when convenient.",
        path="main.py",
        line_start=3,
        line_end=3,
        deterministic=True,
    ).model_dump(mode="json")


def queue_timeout_report(samples: dict[str, Any]) -> dict[str, Any]:
    current = samples["current"]
    targets = (FIXED_TARGET, MINIMUM_TARGET, SHADOW_TARGET)
    checks: list[dict[str, Any]] = []
    for check_id in REQUIRED_CHECKS:
        if check_id in contract.PER_TARGET_CHECKS:
            checks.extend(
                skipped_check(check_id, target, reason="queue_timeout")
                for target in targets
            )
        else:
            checks.append(skipped_check(check_id, reason="queue_timeout"))
    report = contract.ReviewReport.model_validate(
        {
            **report_shell("failed", 2),
            "archive_sha256": current["archive_sha256"],
            "error_code": "queue_timeout",
            "completed_at": SAMPLE_COMPLETED_AT,
            "source_verification": {"scope": "unverified"},
            "checks": checks,
            "coverage": {
                "required_checks": REQUIRED_CHECKS,
                "skipped": REQUIRED_CHECKS,
                "complete": False,
                "targets": [
                    {
                        "target": target,
                        "checks": {"runtime": "skipped", "osv_dependency": "skipped"},
                    }
                    for target in targets
                ],
            },
            "findings": [],
            "suggested_category": "utility",
            "risk_level": "medium",
            "recommendation": "manual_review",
            "summary": "Queue deadline elapsed before the request started; source is unverified.",
            "key_points": (
                "Never dequeued; started_at is omitted and routing goes to manual review.",
            ),
        }
    )
    return report.model_dump(mode="json")


def queue_timeout_with_completed_checks_report(
    samples: dict[str, Any],
) -> dict[str, Any]:
    report = copy.deepcopy(example_reports(samples)["completed"])
    report["status"] = "failed"
    report["error_code"] = "queue_timeout"
    report.pop("started_at", None)
    report["source_verification"] = {"scope": "unverified"}
    report["findings"] = []
    return report


def queue_timeout_with_blocked_check_report(samples: dict[str, Any]) -> dict[str, Any]:
    report = queue_timeout_report(samples)
    for check in report["checks"]:
        if check["id"] == "static_ast_graph":
            check["status"] = "blocked"
            check["reason"] = "static_policy_blocked"
            break
    report["coverage"]["skipped"] = [
        item for item in report["coverage"]["skipped"] if item != "static_ast_graph"
    ]
    report["coverage"]["blocked"] = ["static_ast_graph"]
    return report


def queue_timeout_with_findings_report(samples: dict[str, Any]) -> dict[str, Any]:
    report = queue_timeout_report(samples)
    report["findings"] = [
        contract.ReportFinding(
            check_id="static_ast_graph",
            rule_id="PY001",
            severity="high",
            category="dangerous_execution",
            message="Unstarted queue timeout report must not carry risk findings.",
            deterministic=True,
        ).model_dump(mode="json")
    ]
    return report


def pyright_and_dependency_report(base_report: dict[str, Any]) -> dict[str, Any]:
    report = copy.deepcopy(base_report)
    report["checks"].append(pyright_check())
    report["coverage"]["completed"].append("pyright_typecheck")
    for check in report["checks"]:
        if check["id"] != "osv_dependency":
            continue
        is_fixed = check.get("target", {}).get("name") == FIXED_TARGET["name"]
        check["evidence"].update(
            framework_package_count=180 if is_fixed else 0,
            plugin_package_count=32 if is_fixed else 0,
            vulnerability_count=2 if is_fixed else 0,
            framework_vulnerability_count=1 if is_fixed else 0,
            plugin_vulnerability_count=1 if is_fixed else 0,
        )
    report["findings"].extend(
        [
            pyright_finding(),
            contract.ReportFinding(
                check_id="osv_dependency",
                rule_id="GHSA-rr9w-vmjp-9cg9",
                severity="medium",
                category="dependency",
                message="Framework baseline pillow 13.0.0 matches GHSA-rr9w-vmjp-9cg9.",
                deterministic=True,
                target=contract.RuntimeTargetRef(**FIXED_TARGET),
                advisory_id="GHSA-rr9w-vmjp-9cg9",
                package_name="pillow",
                package_version="13.0.0",
                dependency_origin="framework",
            ).model_dump(mode="json"),
            contract.ReportFinding(
                check_id="osv_dependency",
                rule_id="GHSA-plugin-sample-1",
                severity="medium",
                category="dependency",
                message="Plugin dependency requests 2.31.0 matches an OSV advisory.",
                deterministic=True,
                target=contract.RuntimeTargetRef(**FIXED_TARGET),
                advisory_id="GHSA-plugin-sample-1",
                package_name="requests",
                package_version="2.31.0",
                dependency_origin="plugin",
            ).model_dump(mode="json"),
        ]
    )
    report["summary"] = (
        "Pyright side check, one framework baseline advisory and one plugin advisory reported."
    )
    report["key_points"] = [
        "Pyright side check is informational and does not affect routing.",
        "One framework baseline dependency advisory and one plugin dependency advisory.",
    ]
    return contract.ReviewReport.model_validate(report).model_dump(mode="json")


def pyright_side_status_report(
    base_report: dict[str, Any], pyright_status: str
) -> dict[str, Any]:
    report = copy.deepcopy(base_report)
    reason = (
        "pyright_timeout" if pyright_status == "degraded" else "pyright_internal_error"
    )
    report["checks"].append(pyright_check(status=pyright_status, reason=reason))
    report["coverage"][pyright_status] = ["pyright_typecheck"]
    report["coverage"]["complete"] = True
    report["summary"] = (
        f"Required checks completed; optional pyright_typecheck ended {pyright_status}."
    )
    return contract.ReviewReport.model_validate(report).model_dump(mode="json")


def _set_pyright_finding(payload: dict[str, Any], **changes: Any) -> None:
    finding = next(
        item for item in payload["findings"] if item["check_id"] == "pyright_typecheck"
    )
    finding.update(changes)


def examples(samples: dict[str, Any]) -> dict[str, tuple[str, str, dict[str, Any]]]:
    """Return file name -> (model name, expectation, payload) for every sample payload."""

    reports = example_reports(samples)
    valid: dict[str, tuple[str, str, dict[str, Any]]] = {
        "review-request.json": ("ReviewRequest", "valid", example_request(samples)),
        "review-request-upload.json": (
            "ReviewRequest",
            "valid",
            {
                **example_request(samples, with_base=False),
                "origin_kind": "upload",
                "technical_context": {
                    "runtime_targets": [],
                    "required_checks": [
                        "archive_verify",
                        "static_ast_graph",
                        "yara_offline",
                    ],
                    "full_review_required": True,
                    "allowed_categories": ["utility", "other"],
                    "ocr_policy": {"mode": "disabled"},
                    "egress_observation": {"enabled": False},
                    "declared_egress_domains": [],
                    "time_limits": {
                        "queue_timeout_seconds": 1800,
                        "execution_timeout_seconds": 300,
                        "heartbeat_interval_seconds": 15,
                        "heartbeat_stale_seconds": 60,
                        "deadline_at": SAMPLE_DEADLINE,
                    },
                },
            },
        ),
        "review-request-accepted.json": (
            "ReviewRequestAccepted",
            "valid",
            example_accepted(),
        ),
        "review-report-queued.json": ("ReviewReport", "valid", reports["queued"]),
        "review-report-in-progress.json": (
            "ReviewReport",
            "valid",
            reports["in-progress"],
        ),
        "review-report-completed.json": ("ReviewReport", "valid", reports["completed"]),
        "review-report-degraded.json": ("ReviewReport", "valid", reports["degraded"]),
        "review-report-failed.json": ("ReviewReport", "valid", reports["failed"]),
        "reviewer-heartbeat.json": ("ReviewerHeartbeat", "valid", example_heartbeat()),
        "review-report-failed-queue-timeout.json": (
            "ReviewReport",
            "valid",
            queue_timeout_report(samples),
        ),
        "review-report-completed-pyright-and-framework-dep.json": (
            "ReviewReport",
            "valid",
            pyright_and_dependency_report(reports["completed"]),
        ),
        "review-report-completed-pyright-degraded.json": (
            "ReviewReport",
            "valid",
            pyright_side_status_report(reports["completed"], "degraded"),
        ),
        "review-report-completed-pyright-failed.json": (
            "ReviewReport",
            "valid",
            pyright_side_status_report(reports["completed"], "failed"),
        ),
        "reviewer-heartbeat-result-applied.json": (
            "ReviewerHeartbeatResult",
            "valid",
            {"applied": True, "reason": ""},
        ),
        "reviewer-heartbeat-result-replayed.json": (
            "ReviewerHeartbeatResult",
            "valid",
            {"applied": False, "reason": "replayed"},
        ),
        "callback-result-applied.json": (
            "CallbackResult",
            "valid",
            {"applied": True, "reason": ""},
        ),
        "callback-result-duplicate.json": (
            "CallbackResult",
            "valid",
            {"applied": False, "reason": "duplicate", "last_applied_sequence": 3},
        ),
        "callback-result-backoff.json": (
            "CallbackResult",
            "valid",
            {
                "applied": False,
                "reason": "duplicate_in_progress",
                "last_applied_sequence": 2,
                "retry_after_seconds": 15,
            },
        ),
        "protocol-error.json": (
            "ProtocolError",
            "valid",
            {
                "error_code": "queue_full",
                "message": "Reviewer queue is full",
                "retry_after_seconds": 30,
            },
        ),
        "review-headers.json": (
            "ReviewHeaders",
            "valid",
            {
                "protocol": "1",
                "sender": "market",
                "key_id": "market-2026-01",
                "timestamp": VECTOR_TIMESTAMP,
                "nonce": "AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE",
                "signature": "ed25519=" + "A" * 86,
            },
        ),
    }

    def changed(source: str, mutate: Any) -> dict[str, Any]:
        payload = copy.deepcopy(valid[source][2])
        mutate(payload)
        return payload

    invalid: dict[str, tuple[str, str, dict[str, Any]]] = {
        "review-request-unknown-field.json": (
            "ReviewRequest",
            "invalid",
            changed(
                "review-request.json", lambda p: p.__setitem__("callback_secret", "x")
            ),
        ),
        "review-request-runtime-without-osv.json": (
            "ReviewRequest",
            "invalid",
            changed(
                "review-request-upload.json",
                lambda p: p["technical_context"]["required_checks"].append("runtime"),
            ),
        ),
        "review-request-base-equals-current.json": (
            "ReviewRequest",
            "invalid",
            changed(
                "review-request.json",
                lambda p: p["base_source"].__setitem__(
                    "archive_sha256", p["source"]["archive_sha256"]
                ),
            ),
        ),
        "review-request-metadata-identity-mismatch.json": (
            "ReviewRequest",
            "invalid",
            changed(
                "review-request.json",
                lambda p: p["metadata"].__setitem__("version", "v9.9.9"),
            ),
        ),
        "review-request-callback-with-query.json": (
            "ReviewRequest",
            "invalid",
            changed(
                "review-request.json",
                lambda p: p.__setitem__("callback_url", p["callback_url"] + "?token=1"),
            ),
        ),
        "review-report-queued-with-start-time.json": (
            "ReviewReport",
            "invalid",
            changed(
                "review-report-queued.json",
                lambda p: p["progress"].__setitem__("started_at", SAMPLE_STARTED_AT),
            ),
        ),
        "review-report-progress-with-terminal-fields.json": (
            "ReviewReport",
            "invalid",
            changed(
                "review-report-in-progress.json",
                lambda p: p.__setitem__("risk_level", "low"),
            ),
        ),
        "review-report-completed-with-failed-check.json": (
            "ReviewReport",
            "invalid",
            changed(
                "review-report-completed.json",
                lambda p: p["checks"][0].__setitem__("status", "failed"),
            ),
        ),
        "review-report-failed-without-error-code.json": (
            "ReviewReport",
            "invalid",
            changed(
                "review-report-failed.json", lambda p: p.__setitem__("error_code", "")
            ),
        ),
        "review-report-completed-without-start-time.json": (
            "ReviewReport",
            "invalid",
            changed("review-report-completed.json", lambda p: p.pop("started_at")),
        ),
        "review-report-failed-other-error-without-start-time.json": (
            "ReviewReport",
            "invalid",
            changed("review-report-failed.json", lambda p: p.pop("started_at")),
        ),
        "review-report-queue-timeout-with-completed-checks.json": (
            "ReviewReport",
            "invalid",
            queue_timeout_with_completed_checks_report(samples),
        ),
        "review-report-queue-timeout-with-blocked-check.json": (
            "ReviewReport",
            "invalid",
            queue_timeout_with_blocked_check_report(samples),
        ),
        "review-report-queue-timeout-with-findings.json": (
            "ReviewReport",
            "invalid",
            queue_timeout_with_findings_report(samples),
        ),
        "review-report-pyright-finding-low-severity.json": (
            "ReviewReport",
            "invalid",
            changed(
                "review-report-completed-pyright-and-framework-dep.json",
                lambda p: _set_pyright_finding(p, severity="low"),
            ),
        ),
        "review-report-non-osv-finding-with-dependency-origin.json": (
            "ReviewReport",
            "invalid",
            changed(
                "review-report-completed-pyright-and-framework-dep.json",
                lambda p: _set_pyright_finding(p, dependency_origin="framework"),
            ),
        ),
        "review-report-bucket-mismatch.json": (
            "ReviewReport",
            "invalid",
            changed(
                "review-report-degraded.json",
                lambda p: p["coverage"]["degraded"].clear(),
            ),
        ),
        "review-report-meta-too-many-entries.json": (
            "ReviewReport",
            "invalid",
            changed(
                "review-report-completed.json",
                lambda p: p["engine"]["snapshot"].__setitem__(
                    "meta", {f"key_{index}": index for index in range(17)}
                ),
            ),
        ),
        "review-report-meta-value-too-long.json": (
            "ReviewReport",
            "invalid",
            changed(
                "review-report-completed.json",
                lambda p: p["engine"]["snapshot"]["meta"].__setitem__(
                    "note", "x" * 257
                ),
            ),
        ),
        "review-report-check-extra-field.json": (
            "ReviewReport",
            "invalid",
            changed(
                "review-report-completed.json",
                lambda p: p["checks"][0].__setitem__("ignored_extra", True),
            ),
        ),
        "review-report-model-finding-deterministic.json": (
            "ReviewReport",
            "invalid",
            changed(
                "review-report-completed.json",
                lambda p: p["findings"][0].__setitem__("deterministic", True),
            ),
        ),
        "review-report-finding-without-runtime-target.json": (
            "ReviewReport",
            "invalid",
            changed(
                "review-report-completed.json",
                lambda p: p["findings"][0].__setitem__("check_id", "runtime"),
            ),
        ),
        "reviewer-heartbeat-active-over-capacity.json": (
            "ReviewerHeartbeat",
            "invalid",
            changed(
                "reviewer-heartbeat.json", lambda p: p.__setitem__("active_count", 2)
            ),
        ),
        "reviewer-heartbeat-not-ready-without-reason.json": (
            "ReviewerHeartbeat",
            "invalid",
            changed(
                "reviewer-heartbeat.json",
                lambda p: (p.__setitem__("ready", False), p.__setitem__("reason", "")),
            ),
        ),
        "review-headers-short-nonce.json": (
            "ReviewHeaders",
            "invalid",
            changed(
                "review-headers.json", lambda p: p.__setitem__("nonce", "tooshort")
            ),
        ),
        "callback-result-applied-with-reason.json": (
            "CallbackResult",
            "invalid",
            changed(
                "callback-result-applied.json",
                lambda p: p.__setitem__("reason", "duplicate"),
            ),
        ),
    }
    return {**valid, **invalid}


def nonce(fill: int) -> str:
    return base64.urlsafe_b64encode(bytes([fill]) * 32).rstrip(b"=").decode("ascii")


def signing_vectors(samples: dict[str, Any]) -> dict[str, Any]:
    request_body = contract.canonical_json_bytes(example_request(samples))
    report_body = contract.canonical_json_bytes(example_reports(samples)["completed"])
    status_path = contract.request_status_path(REQUEST_ID)
    keys = {
        name: {"seed_hex": seed, "public_key_hex": public_key_hex(name)}
        for name, seed in SEEDS.items()
    }
    registered = {
        name: {"sender": SENDERS[name], "key_id": KEY_IDS[name]}
        for name in ("market", "reviewer")
    }
    unregistered = {
        "sender": SENDERS["unregistered"],
        "key_id": KEY_IDS["unregistered"],
    }
    cases: list[dict[str, Any]] = []

    def signed(
        name: str,
        *,
        signer: str,
        method: str,
        path: str,
        body: bytes,
        stamp: str = VECTOR_TIMESTAMP,
        fill: int = 1,
        expect: str = "valid",
        **extra: Any,
    ) -> None:
        value = nonce(fill)
        headers = signing.build_headers(
            key_id=KEY_IDS[signer],
            sender=SENDERS[signer],
            private_key=private_key(signer),
            method=method,
            path=path,
            body=body,
            timestamp=stamp,
            nonce=value,
        )
        cases.append(
            {
                "name": name,
                "headers": headers,
                "method": method,
                "path": path,
                "body": body.decode("utf-8"),
                "signing_lines": contract.signing_payload(
                    method, path, stamp, value, body
                )
                .decode("utf-8")
                .split("\n"),
                "signature": headers[contract.HEADER_SIGNATURE],
                "expect": expect,
                **extra,
            }
        )
        return headers

    signed(
        "dispatch-accept",
        signer="market",
        method="POST",
        path=contract.DISPATCH_PATH,
        body=request_body,
        fill=1,
    )
    signed(
        "dispatch-idempotent-resend",
        signer="market",
        method="POST",
        path=contract.DISPATCH_PATH,
        body=request_body,
        stamp=str(int(VECTOR_TIMESTAMP) + 20),
        fill=2,
    )
    signed(
        "dispatch-body-tampered",
        signer="market",
        method="POST",
        path=contract.DISPATCH_PATH,
        body=request_body,
        fill=3,
        expect="review_signature_invalid",
        verify_body='{"schema_version":"1.2","request_id":"other"}',
    )
    signed(
        "dispatch-path-rewritten",
        signer="market",
        method="POST",
        path=contract.DISPATCH_PATH,
        body=request_body,
        fill=4,
        expect="review_signature_invalid",
        verify_path="/reviewer" + contract.DISPATCH_PATH,
    )
    signed(
        "status-empty-body",
        signer="market",
        method="GET",
        path=status_path,
        body=b"",
        fill=5,
    )
    callback_headers = signed(
        "callback-delivery",
        signer="reviewer",
        method="POST",
        path=contract.CALLBACK_PATH,
        body=report_body,
        fill=6,
    )
    signed(
        "callback-nonce-replayed",
        signer="reviewer",
        method="POST",
        path=contract.CALLBACK_PATH,
        body=report_body,
        fill=6,
        expect="review_nonce_replayed",
        replay_nonce=True,
    )
    signed(
        "callback-timestamp-skewed",
        signer="reviewer",
        method="POST",
        path=contract.CALLBACK_PATH,
        body=report_body,
        fill=7,
        expect="review_timestamp_skewed",
        now_offset_seconds=301,
    )
    signed(
        "heartbeat-unregistered-sender",
        signer="unregistered",
        method="POST",
        path=contract.HEARTBEAT_PATH,
        body=contract.canonical_json_bytes(example_heartbeat()),
        fill=8,
        expect="review_key_unknown",
    )

    def malformed(name: str, headers: dict[str, Any], expect: str) -> None:
        cases.append(
            {
                "name": name,
                "headers": headers,
                "method": "POST",
                "path": contract.CALLBACK_PATH,
                "body": report_body.decode("utf-8"),
                "expect": expect,
            }
        )

    malformed(
        "callback-wrong-protocol",
        {**callback_headers, contract.HEADER_PROTOCOL: "2"},
        "review_protocol_unsupported",
    )
    malformed(
        "callback-signature-malformed",
        {**callback_headers, contract.HEADER_SIGNATURE: "ed25519=AAAA"},
        "review_headers_invalid",
    )
    malformed(
        "callback-missing-nonce",
        {
            key: value
            for key, value in callback_headers.items()
            if key != contract.HEADER_NONCE
        },
        "review_headers_invalid",
    )
    malformed("callback-unsigned", {}, "review_headers_invalid")
    return {
        "protocol": contract.PROTOCOL_HEADER,
        "schema_version": contract.SCHEMA_VERSION,
        "description": (
            "Signature test vectors with published seeds. signing_lines is the six-line base "
            "string joined by LF without a trailing newline; body is the raw request body."
        ),
        "timestamp": VECTOR_TIMESTAMP,
        "keys": keys,
        "senders": registered,
        "unregistered": unregistered,
        "cases": cases,
    }


def build_outputs() -> tuple[dict[str, bytes], list[str]]:
    """Return the generated files by relative path and the names of the hand-written files."""

    sample_blobs, samples = build_samples()
    outputs: dict[str, bytes] = dict(sample_blobs)
    outputs["samples/manifest.json"] = json_bytes(samples)
    for name, document in sorted(contract.contract_schemas().items()):
        outputs[f"schema/{name}.json"] = json_bytes(document, sort_keys=True)
    index: dict[str, dict[str, str]] = {}
    for name, (model, expectation, payload) in sorted(examples(samples).items()):
        outputs[f"examples/{name}"] = json_bytes(payload)
        index[name] = {"model": model, "expect": expectation}
    outputs["examples/index.json"] = json_bytes(index, sort_keys=True)
    outputs["vectors/signing.json"] = json_bytes(signing_vectors(samples))
    return outputs, ["README.md", "parameters.md"]


def manifest_bytes() -> bytes:
    # Sorting by the relative path string keeps the order identical on Windows and Linux, where
    # sorting Path objects follows different case rules.
    files = [
        {"path": relative, "sha256": _digest(CONTRACT_DIR / relative)}
        for relative in sorted(_relative_paths())
        if relative != "manifest.json"
    ]
    document = {
        "schema_version": contract.SCHEMA_VERSION,
        "generated_by": "scripts/build_external_review_contract.py",
        "files": files,
    }
    return json_bytes(document, sort_keys=True)


def _relative_paths() -> list[str]:
    return [
        path.relative_to(CONTRACT_DIR).as_posix()
        for path in CONTRACT_DIR.rglob("*")
        if path.is_file()
    ]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write() -> None:
    outputs, _ = build_outputs()
    CONTRACT_DIR.mkdir(parents=True, exist_ok=True)
    for relative, blob in outputs.items():
        target = CONTRACT_DIR / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob)
    (CONTRACT_DIR / "manifest.json").write_bytes(manifest_bytes())
    print(f"wrote {len(outputs)} generated files and manifest.json to {CONTRACT_DIR}")


def check() -> int:
    outputs, hand_written = build_outputs()
    problems = []
    for relative, blob in outputs.items():
        target = CONTRACT_DIR / relative
        if not target.is_file():
            problems.append(f"missing {relative}")
        elif target.read_bytes() != blob:
            problems.append(f"outdated {relative}")
    manifest_path = CONTRACT_DIR / "manifest.json"
    if not manifest_path.is_file():
        problems.append("missing manifest.json")
    elif manifest_path.read_bytes() != manifest_bytes():
        problems.append("outdated manifest.json")
    for relative in sorted(_relative_paths()):
        if (
            relative != "manifest.json"
            and relative not in outputs
            and relative not in hand_written
        ):
            problems.append(f"untracked {relative}")
    for problem in problems:
        print(problem)
    if problems:
        print(
            "contract directory is out of date; rerun scripts/build_external_review_contract.py"
        )
        return 1
    print(
        f"contract directory matches the wire models ({len(outputs)} generated files)"
    )
    return 0


def main() -> int:
    if "--check" in sys.argv[1:]:
        return check()
    write()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
