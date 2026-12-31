from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from packaging.version import Version

from app.artifacts import metadata_runtime
from app.artifacts.archive import ArchivePrechecker
from app.artifacts.diff import DIFF_TOOL_VERSION
from app.artifacts.external_review_contract import ReviewReport, ReviewRequest
from app.artifacts.external_review_evidence import materialize_review_report
from app.artifacts.metadata_runtime import (
    INDEX_URL,
    MINIMUM_STAGE,
    SHADOW_STAGE,
    MetadataRuntimePolicy,
    ReleaseDirectory,
    ReleaseIndex,
    precheck_selection,
    select_runtime,
)
from app.artifacts.orchestration import ReviewOrchestrator
from app.artifacts.policy import parse_review_policy, review_policy_sha256
from app.artifacts.repository import InMemoryArtifactRepository
from app.artifacts.routing_evaluator import RouteKind, RoutingEvaluator
from app.artifacts.stages import DiffGraphStage, StageContext
from app.artifacts.runtime import build_artifact_runtime
from app.artifacts.storage import LocalArtifactStorage
from app.config import load_settings
from app.store import InMemoryMarketStore
from test_artifact_orchestration import _external_settings
from test_artifact_pipeline import byte_stream, plugin_zip
from tests.support.http import mock_http

pytestmark = pytest.mark.unit

DIGEST = "sha256:" + "d" * 64
CONFIG = MetadataRuntimePolicy(mode="minimum", astrbot="4.30.3", python="3.12")
INDEX = ReleaseIndex(
    tuple(map(Version, ["4.10.0", "4.16.0", "4.16.2", "4.26.6", "4.30.3"])), "123", "c" * 64
)


def _runtime_policy_payload(*, targets: list[dict[str, str]] | None = None) -> dict[str, Any]:
    return {
        "schema_version": "1",
        "required_stages": ["static", "diff", "archive_verify", "runtime", "dependency"],
        "runtime_targets": (
            [{"astrbot": "4.26.5", "python": "3.12"}] if targets is None else targets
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
        "dependency": {"enabled": True, "max_severity": "high", "max_data_age_hours": 24},
        "routing": {"auto_approve": False, "manual_review_at": "low"},
    }


@pytest.mark.parametrize(
    ("constraint", "version", "reason", "error"),
    [
        (">=4.10", "4.10.0", "minimum", ""),
        (">4.10,!=4.16.0,<5", "4.16.2", "minimum", ""),
        ("~=4.16.1", "4.16.2", "minimum", ""),
        ("==4.16.*", "4.16.0", "minimum", ""),
        ("==4.26.6", "4.26.6", "minimum", ""),
        ("<5,!=4.10.0", "4.30.3", "baseline", ""),
        ([">=4.16"], "4.30.3", "baseline", ""),
        (4.16, "4.30.3", "baseline", ""),
        (False, "4.30.3", "baseline", ""),
        (None, "4.30.3", "baseline", ""),
        ({"min": "4.16"}, "4.30.3", "baseline", ""),
        ("!=4.30.*", "", "baseline", "baseline_unavailable"),
        (">=8", "", "minimum", "no_matching_release"),
        ("4.16.0", "", "", "invalid_astrbot_specifier"),
        ("https://example.invalid", "", "", "invalid_astrbot_specifier"),
    ],
)
def test_published_minimum_or_satisfying_baseline(
    constraint: Any, version: str, reason: str, error: str
) -> None:
    snapshot = select_runtime(CONFIG, {"astrbot_version": constraint}, DIGEST, INDEX)
    assert (snapshot["astrbot"], snapshot["reason"], snapshot["error"]) == (version, reason, error)
    assert snapshot["constraint"] == constraint
    if not isinstance(constraint, str):
        assert snapshot["diagnostic"] == "non_string_ignored"
    if version == "4.26.6":
        assert snapshot["target"]["astrbot_commit"] == "5d10e0d428b41308cc63215db00359c61ee17195"


def test_unavailable_lowest_is_not_replaced_by_a_supported_release() -> None:
    index = ReleaseIndex((Version("4.0.post1"), Version("4.16.0")), "1", "a" * 64)
    selected = select_runtime(CONFIG, {"astrbot_version": ">=4"}, "unavailable", index)
    assert selected["astrbot"] == "4.0.post1" and selected["error"] == "unsupported_runtime_target"
    assert (
        select_runtime(CONFIG, {"astrbot_version": ">=4"}, DIGEST, index)["target"][
            "astrbot_version"
        ]
        == "4.0.post1"
    )
    assert select_runtime(CONFIG, {}, DIGEST, None)["error"] == "pypi_directory_unavailable"
    newer = ReleaseIndex((*INDEX.versions, Version("4.30.5")), "2", "d" * 64)
    selected = select_runtime(CONFIG, {}, DIGEST, newer)
    assert selected["reason"] == "latest"
    assert selected["target"]["astrbot_version"] == "4.30.5"
    empty = ReleaseIndex((), "3", "e" * 64)
    assert select_runtime(CONFIG, {}, DIGEST, empty)["error"] == "no_stable_release"


def test_pypi_directory_coalesces_requests_and_filters_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "name": "astrbot",
                "files": [
                    {"filename": "astrbot-4.15.0.tar.gz", "yanked": ""},
                    {"filename": "astrbot-4.16.0rc1.tar.gz"},
                    {"filename": "astrbot-4.16.0.tar.gz", "yanked": True},
                    {"filename": "astrbot-4.16.0-py3-none-any.whl", "yanked": False},
                ],
            },
            headers={"X-PyPI-Last-Serial": "91"},
        )

    mock_http(monkeypatch, metadata_runtime, reply)

    async def scenario() -> list[ReleaseIndex | None]:
        directory = ReleaseDirectory()
        return await asyncio.gather(*(directory.get() for _ in range(10)))

    indices = asyncio.run(scenario())
    release_indices = [index for index in indices if index is not None]
    assert len(release_indices) == 10
    assert len(requests) == 1 and str(requests[0].url) == INDEX_URL
    assert requests[0].headers["Accept"] == "application/vnd.pypi.simple.v1+json"
    assert all(
        index.versions == (Version("4.16.0"),) and index.serial == "91" for index in release_indices
    )


@pytest.mark.parametrize(
    ("mode", "plugin_changed"), [("shadow", False), ("minimum", False), ("minimum", True)]
)
def test_zip_snapshot_drives_external_dispatch_materialization_and_route(
    tmp_path: Path, mode: str, plugin_changed: bool
) -> None:
    async def scenario() -> None:
        store = InMemoryMarketStore()
        owner = store.upsert_github_user({"id": "u-1", "login": "alice", "name": "Alice"})
        plugin = store.register_plugin(
            owner,
            {
                "name": "astrbot_plugin_demo",
                "display_name": "Demo",
                "desc": "Demo plugin",
                "author": "Alice",
                "repo": "https://github.com/alice/astrbot_plugin_demo",
                "tags": [],
                "category": "other",
            },
        )
        updated_plugin = store.update_plugin_metadata(plugin["id"], {"repo_version": "v1.2.3"})
        assert updated_plugin is not None
        plugin = updated_plugin
        repo = InMemoryArtifactRepository(store=store)
        storage = LocalArtifactStorage(tmp_path, "https://cdn.example.test")
        policy_data = _runtime_policy_payload(targets=[{"astrbot": "4.16.0", "python": "3.12"}])
        policy_data["routing"].update(auto_approve=True, degraded_action="fail_closed")
        policy_data["metadata_runtime"] = {**CONFIG.model_dump(), "mode": mode}
        policy = await repo.create_review_policy(
            {
                "version": "minimum-v1",
                "status": "active",
                "schema_version": "1",
                "policy": policy_data,
                "policy_sha256": review_policy_sha256(policy_data),
            }
        )
        archive = io.BytesIO()
        with (
            zipfile.ZipFile(io.BytesIO(plugin_zip(version="v1.2.3"))) as src,
            zipfile.ZipFile(archive, "w") as dest,
        ):
            for name in src.namelist():
                content = src.read(name)
                if name == "metadata.yaml":
                    content += b'astrbot_version: ">=4.16.0"\n'
                dest.writestr(name, content)
        data = archive.getvalue()
        stored = await storage.put_quarantine(
            byte_stream(data), "artifacts/artifact_01/source.zip", len(data)
        )
        artifact = await repo.create_artifact(
            {
                "id": "artifact_01",
                "plugin_id": plugin["id"],
                "source_type": "upload",
                "source_repo": plugin["repo"],
                "version": "v1.2.3",
                "normalized_version": "1.2.3",
                "size_bytes": len(data),
                "quarantine_key": stored.key,
                "archive_sha256": hashlib.sha256(data).hexdigest(),
                "submitted_by": owner["id"],
                "policy_version_id": policy["id"],
            }
        )

        def ctx(job: dict[str, Any], artifact_record: dict[str, Any]) -> StageContext:
            return StageContext.create(
                job=job,
                artifact=artifact_record,
                policy=policy,
                repository=repo,
                storage=storage,
                tools={"prechecker": ArchivePrechecker(load_settings({}).artifacts)},
                logger=logging.getLogger(__name__),
            )

        settings = load_settings(
            {
                "ARTIFACTS_ENABLED": "true",
                "DATABASE_URL": "postgresql://example.invalid/market",
                "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
                "ARTIFACT_LOCAL_ROOT": str(tmp_path),
                "EXTERNAL_REVIEW_RUNTIME_IMAGE_DIGEST": DIGEST,
            }
        )
        runtime = build_artifact_runtime(settings, store)
        await runtime.start(store)
        job_runner = runtime.job_runner
        assert job_runner is not None
        precheck = job_runner._review_stages["precheck"]
        precheck.directory.get = AsyncMock(return_value=INDEX)
        pre = await precheck.execute(
            ctx({"id": "pre", "type": "precheck", "attempts": 1}, artifact)
        )
        assert pre.kind.value == "completed"
        artifact = await repo.get_artifact(artifact["id"])
        assert artifact is not None
        runs = await repo.list_review_runs(artifact["id"])
        snapshot = precheck_selection(runs, policy["id"])
        assert snapshot["constraint"] == ">=4.16.0" and snapshot["index_sha256"] == INDEX.sha256
        assert runs[0]["raw_result"]["pypi_stable_releases"] == [str(v) for v in INDEX.versions]
        prekey = next(r["idempotency_key"] for r in runs if r["type"] == "precheck")
        retries = await asyncio.gather(
            *(
                repo.create_review_run(
                    {
                        "artifact_id": artifact["id"],
                        "type": "precheck",
                        "policy_version_id": policy["id"],
                        "idempotency_key": prekey,
                        "raw_result": {"runtime_selection": {"astrbot": "9.0.0"}},
                    }
                )
                for _ in range(2)
            )
        )
        assert all(r["raw_result"]["runtime_selection"] == snapshot for r in retries)

        diff_stage = DiffGraphStage()
        diff_outcome = await diff_stage.execute(
            ctx(
                {
                    "id": "diff-job",
                    "type": "diff_graph",
                    "policy_version_id": policy["id"],
                    "payload": {"stage": "diff", "tool_version": DIFF_TOOL_VERSION},
                    "attempts": 1,
                },
                artifact,
            )
        )
        assert diff_outcome.kind.value == "completed"

        ext_settings = _external_settings()
        orchestrator = ReviewOrchestrator(repo, external_review_settings=ext_settings)
        await orchestrator.reconcile(artifact["id"])
        req_row = (await repo.list_external_review_requests(artifact["id"]))[0]
        wire_req = ReviewRequest.model_validate_json(req_row["request_body"])
        dynamic_name = SHADOW_STAGE if mode == "shadow" else MINIMUM_STAGE
        target_names = {t.name for t in wire_req.technical_context.runtime_targets}
        assert target_names == (
            {SHADOW_STAGE, "runtime:4.16.0:python-3.12"} if mode == "shadow" else {MINIMUM_STAGE}
        )
        assert wire_req.technical_context.runtime_selection is not None
        assert wire_req.technical_context.runtime_selection.astrbot == "4.16.0"

        now = datetime.now(UTC)
        sbom_sha = "f" * 64
        targets_payload: list[dict[str, Any]] = []
        checks_payload: list[dict[str, Any]] = [
            {
                "id": "archive_verify",
                "status": "completed",
                "duration_ms": 20,
                "version": "archive-verify-1.0.0",
                "reason": "",
                "evidence": {
                    "meta": {},
                    "scope": "full",
                    "archive_sha256": artifact["archive_sha256"],
                    "tree_sha256": artifact["tree_sha256"],
                    "archive_size_bytes": artifact["size_bytes"],
                    "changed_path_count": 0,
                    "changed_paths": [],
                },
            },
            {
                "id": "static_ast_graph",
                "status": "completed",
                "duration_ms": 40,
                "version": "static-v3",
                "reason": "",
                "evidence": {
                    "meta": {},
                    "static": {
                        "ruleset_version": "py-rules-v3",
                        "scanned_file_count": 3,
                        "finding_count": 0,
                        "entrypoints": ["main.py"],
                    },
                    "import_graph": {
                        "tool_version": "import-graph-v2",
                        "complete": True,
                        "node_count": 1,
                        "edge_count": 0,
                        "reachable_path_count": 1,
                        "unreachable_path_count": 0,
                        "entrypoints": ["main.py"],
                    },
                },
            },
        ]
        findings_payload: list[dict[str, Any]] = []
        for target in wire_req.technical_context.runtime_targets:
            target_dict = target.model_dump(mode="json")
            if target.role == "shadow":
                checks_payload.append(
                    {
                        "id": "runtime",
                        "status": "failed",
                        "duration_ms": 100,
                        "version": "runtime-v1",
                        "reason": "runtime_image_unavailable",
                        "target": target_dict,
                        "evidence": {
                            "meta": {},
                            "install": "skipped",
                            "smoke": "skipped",
                            "network": "unknown",
                            "container_image_digest": target.image_digest or DIGEST,
                            "astrbot_version": target.astrbot,
                            "python_version": target.python,
                            "resolved_python_version": target.python,
                            "install_profile": "pypi-only-v1",
                            "smoke_profile": "none",
                        },
                    }
                )
                checks_payload.append(
                    {
                        "id": "osv_dependency",
                        "status": "skipped",
                        "duration_ms": 0,
                        "version": "osv-v1",
                        "reason": "upstream_runtime_failed",
                        "target": target_dict,
                        "evidence": {
                            "meta": {},
                            "package_count": 0,
                            "advisory_source": "",
                            "advisory_sha256": "",
                            "sbom_sha256": sbom_sha,
                        },
                    }
                )
                targets_payload.append(
                    {
                        "target": target_dict,
                        "checks": {"runtime": "failed", "osv_dependency": "skipped"},
                    }
                )
                continue

            checks_payload.append(
                {
                    "id": "runtime",
                    "status": "completed",
                    "duration_ms": 150,
                    "version": "runtime-v1",
                    "reason": "",
                    "target": target_dict,
                    "evidence": {
                        "meta": {},
                        "install": "passed",
                        "smoke": "passed",
                        "network": "passed",
                        "violation_count": 0,
                        "container_image_digest": target.image_digest or DIGEST,
                        "astrbot_version": target.astrbot,
                        "python_version": target.python,
                        "resolved_python_version": f"{target.python}.7",
                        "install_profile": "pypi-only-v1",
                        "smoke_profile": "none",
                        "sbom_sha256": sbom_sha,
                    },
                }
            )
            bad_core = plugin_changed and target.role == "minimum"
            checks_payload.append(
                {
                    "id": "osv_dependency",
                    "status": "blocked" if bad_core else "completed",
                    "duration_ms": 60,
                    "version": "osv-v1",
                    "reason": "core_dependency_modified" if bad_core else "",
                    "target": target_dict,
                    "evidence": {
                        "meta": {},
                        "advisory_source": "osv-mirror-2026-12",
                        "advisory_generated_at": (now - timedelta(hours=1)).isoformat(),
                        "advisory_sha256": "1" * 64,
                        "sbom_sha256": sbom_sha,
                        "package_count": 1,
                        "vulnerability_count": 1 if mode == "shadow" else 0,
                        "dependency_conflict_count": 1 if bad_core else 0,
                    },
                }
            )
            if bad_core:
                findings_payload.append(
                    {
                        "check_id": "osv_dependency",
                        "target": target_dict,
                        "rule_id": "DEP003",
                        "severity": "critical",
                        "category": "dependency_conflict",
                        "deterministic": True,
                        "message": "Plugin installation modified core packages",
                        "path": "requirements.txt",
                        "line_start": 1,
                        "line_end": 1,
                    }
                )
            elif mode == "shadow":
                findings_payload.append(
                    {
                        "check_id": "osv_dependency",
                        "target": target_dict,
                        "rule_id": "DEP001",
                        "severity": "high",
                        "category": "dependency_vulnerability",
                        "deterministic": True,
                        "message": "High advisory in fixed runtime target",
                        "path": "requirements.txt",
                        "line_start": 1,
                        "line_end": 1,
                        "advisory_id": "GHSA-dep001-fixed",
                        "package_name": "fixed-dep",
                        "package_version": "1.2.3",
                    }
                )
            targets_payload.append(
                {
                    "target": target_dict,
                    "checks": {
                        "runtime": "completed",
                        "osv_dependency": "blocked" if bad_core else "completed",
                    },
                }
            )

        has_non_shadow_block = any(c["status"] == "blocked" for c in checks_payload)
        has_shadow_failure = any(
            c.get("target", {}).get("role") == "shadow" and c["status"] == "failed"
            for c in checks_payload
        )
        status_rank = {"failed": 0, "blocked": 1, "degraded": 2, "skipped": 3, "completed": 4}
        worst_by_check: dict[str, str] = {}
        for c in checks_payload:
            cid = str(c["id"])
            st = str(c["status"])
            if cid not in worst_by_check or status_rank[st] < status_rank[worst_by_check[cid]]:
                worst_by_check[cid] = st
        buckets: dict[str, list[str]] = {
            "completed": [],
            "blocked": [],
            "skipped": [],
            "degraded": [],
            "failed": [],
        }
        for cid, st in sorted(worst_by_check.items()):
            buckets[st].append(cid)
        required_checks = ["archive_verify", "static_ast_graph", "runtime", "osv_dependency"]
        report = ReviewReport.model_validate(
            {
                "schema_version": "1.2",
                "request_id": req_row["request_id"],
                "attempt": req_row["attempt"],
                "artifact_id": artifact["id"],
                "policy_version_id": policy["id"],
                "archive_sha256": artifact["archive_sha256"],
                "sequence": 1,
                "status": "degraded"
                if has_shadow_failure
                else ("failed" if has_non_shadow_block else "completed"),
                "error_code": "runtime_image_unavailable"
                if has_shadow_failure
                else ("core_dependency_modified" if has_non_shadow_block else ""),
                "engine": {
                    "name": "astrbot-external-reviewer",
                    "version": "1.2.0",
                    "snapshot": {"meta": {}},
                },
                "started_at": (now - timedelta(seconds=10)).isoformat(),
                "completed_at": now.isoformat(),
                "source_verification": {
                    "archive_sha256": artifact["archive_sha256"],
                    "tree_sha256": artifact["tree_sha256"],
                    "archive_size_bytes": artifact["size_bytes"],
                    "scope": "full",
                },
                "checks": checks_payload,
                "coverage": {
                    "required_checks": required_checks,
                    "completed": buckets["completed"],
                    "blocked": buckets["blocked"],
                    "skipped": buckets["skipped"],
                    "degraded": buckets["degraded"],
                    "failed": buckets["failed"],
                    "complete": set(required_checks) <= set(buckets["completed"]),
                    "targets": targets_payload,
                },
                "findings": findings_payload,
                "suggested_category": "other",
                "risk_level": "critical"
                if plugin_changed
                else ("high" if mode == "shadow" else "info"),
                "recommendation": "reject" if plugin_changed else "manual_review",
                "summary": "Metadata runtime report",
                "key_points": ["Checked runtime target"],
            }
        )
        evidence = materialize_review_report(
            report=report,
            request_row=req_row,
            artifact=artifact,
            policy=parse_review_policy(policy_data),
            artifact_files=await repo.list_artifact_files(artifact["id"]),
            precheck_selection_data=snapshot,
        )
        await repo.apply_external_review_report(
            request_id=req_row["request_id"],
            attempt=req_row["attempt"],
            sequence=report.sequence,
            status=report.status.value,
            raw_body=report.model_dump_json().encode("utf-8"),
            body_sha256="2" * 64,
            report=report.model_dump(mode="json"),
            evidence=evidence,
            now=now,
        )

        visible_runs = await repo.list_review_runs(artifact["id"])
        assert all(r["tool_name"] != "runtime-shadow" for r in visible_runs)
        all_runs = await repo.list_review_runs(artifact["id"], include_shadow=True)
        if mode == "shadow":
            assert any(
                r["coverage"].get("stage_name") == SHADOW_STAGE and r["status"] == "failed"
                for r in all_runs
            )
        else:
            assert any(
                r["coverage"].get("stage_name") == dynamic_name
                and r["coverage"].get("result_valid") is True
                for r in visible_runs
            )

        evaluation = RoutingEvaluator().evaluate(
            artifact=artifact,
            policy=parse_review_policy(policy_data),
            runs=all_runs,
            findings=await repo.list_findings(artifact["id"]),
        )
        expected_kind = (
            RouteKind.AUTO_REJECT
            if plugin_changed
            else (RouteKind.MANUAL_REVIEW if mode == "shadow" else RouteKind.AUTO_APPROVE)
        )
        assert evaluation.kind == expected_kind

    asyncio.run(scenario())


@pytest.mark.parametrize("independent", [False, True])
def test_fail_closed_accounts_for_causal_skips_without_suppressing_independent_risk(
    independent: bool,
) -> None:
    from test_artifact_routing import _artifact, _runs

    data = _runtime_policy_payload()
    data["metadata_runtime"] = CONFIG.model_dump()
    data["routing"].update(auto_approve=True, degraded_action="fail_closed")
    artifact = _artifact(repo_version="v1.0.0")
    policy_id = artifact["policy_version_id"]
    selection = select_runtime(CONFIG, {"astrbot_version": ">=4.10"}, DIGEST, INDEX)
    runs = [
        _runs()[0],
        {
            "id": "pre",
            "policy_version_id": policy_id,
            "status": "succeeded",
            "type": "precheck",
            "raw_result": {"runtime_selection": selection},
        },
        {
            "id": "run-diff",
            "policy_version_id": policy_id,
            "status": "succeeded",
            "type": "diff",
            "coverage": {"stage_name": "diff", "outcome": "completed", "complete": True},
        },
        {
            "id": "run-arch",
            "policy_version_id": policy_id,
            "status": "succeeded",
            "type": "archive_verify",
            "coverage": {"stage_name": "archive_verify", "outcome": "completed", "complete": True},
        },
        {
            "id": "rt",
            "type": "runtime",
            "policy_version_id": policy_id,
            "status": "failed",
            "astrbot_version": "4.10.0",
            "python_version": "3.12",
            "coverage": {"stage_name": MINIMUM_STAGE, "outcome": "degraded"},
        },
        {
            "id": "deps",
            "type": "dependency",
            "policy_version_id": policy_id,
            "status": "cancelled",
            "coverage": {
                "stage_name": "dependency",
                "outcome": "skipped",
                "synthetic": True,
                "upstream": {"runtime": "degraded"},
            },
        },
    ]
    findings = (
        [
            {
                "run_id": "run-static",
                "severity": "critical",
                "deterministic": True,
                "fingerprint": "independent",
            }
        ]
        if independent
        else []
    )
    result = RoutingEvaluator().evaluate(
        artifact=artifact, policy=parse_review_policy(data), runs=runs, findings=findings
    )
    assert result.kind == (RouteKind.AUTO_REJECT if independent else RouteKind.MANUAL_REVIEW)
    assert not result.complete


def test_runtime_without_snapshot_cannot_approve() -> None:
    from test_artifact_routing import _artifact, _runs

    data = _runtime_policy_payload()
    data["required_stages"] = ["static", "runtime"]
    data["dependency"]["enabled"] = False
    data["routing"]["auto_approve"] = True
    data["metadata_runtime"] = CONFIG.model_dump()
    result = RoutingEvaluator().evaluate(
        artifact=_artifact(repo_version="v1.0.0"),
        policy=parse_review_policy(data),
        runs=_runs(),
        findings=[],
    )
    assert (
        result.kind == RouteKind.MANUAL_REVIEW and MINIMUM_STAGE in result.coverage["missing_units"]
    )
