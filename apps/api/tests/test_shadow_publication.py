from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.artifacts.archive import ArchivePrechecker
from app.artifacts.diff import DIFF_TOOL_VERSION
from app.artifacts.external_review_contract import ReviewReport, ReviewRequest
from app.artifacts.external_review_evidence import materialize_review_report
from app.artifacts.jobs import ArtifactJobRunner
from app.artifacts.metadata_runtime import SHADOW_STAGE, select_runtime
from app.artifacts.orchestration import ReviewOrchestrator
from app.artifacts.policy import MetadataRuntimePolicy, parse_review_policy, review_policy_sha256
from app.artifacts.routing_evaluator import RouteKind, RoutingEvaluator
from app.artifacts.storage import LocalArtifactStorage
from app.config import load_settings
from test_artifact_orchestration import _external_settings
from test_artifact_pipeline import byte_stream, plugin_zip
from test_artifact_repository import artifact_payload, make_repository
from test_metadata_runtime import DIGEST, INDEX, _runtime_policy_payload

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("already_dispatched", [False, True])
def test_manual_publish_and_routing_are_isolated_from_shadow_runtime(
    tmp_path: Path, already_dispatched: bool
) -> None:
    async def scenario() -> None:
        repo, owner, plugin = make_repository()
        storage = LocalArtifactStorage(tmp_path, "https://cdn.example.test")
        config = MetadataRuntimePolicy(mode="shadow", astrbot="4.30.3", python="3.12")
        data = _runtime_policy_payload()
        data["dependency"]["enabled"] = False
        data["required_stages"] = ["static", "diff", "archive_verify", "runtime"]
        data["metadata_runtime"] = config.model_dump()
        policy = await repo.create_review_policy(
            {
                "schema_version": "1",
                "version": "shadow-test",
                "status": "active",
                "policy": data,
                "policy_sha256": review_policy_sha256(data),
            }
        )
        archive = plugin_zip()
        stored = await storage.put_quarantine(
            byte_stream(archive), "artifacts/test-shadow/source.zip", len(archive)
        )
        artifact = await repo.create_artifact(
            {
                **artifact_payload(plugin, owner),
                "archive_sha256": stored.sha256,
                "quarantine_key": stored.key,
                "size_bytes": len(archive),
                "tree_sha256": "a" * 64,
                "policy_version_id": policy["id"],
            }
        )
        aid = artifact["id"]
        await repo.transition_review_status(aid, "prechecking")
        await repo.transition_review_status(aid, "scanning")
        metadata = {"name": plugin["name"], "astrbot_version": ">=4.16"}
        selection = select_runtime(config, metadata, DIGEST, INDEX)
        await repo.create_review_run(
            {
                "type": "precheck",
                "artifact_id": aid,
                "status": "succeeded",
                "ruleset_version": "precheck-v3",
                "policy_version_id": policy["id"],
                "raw_result": {
                    "metadata": metadata,
                    "runtime_selection": selection,
                },
            }
        )
        await repo.create_review_run(
            {
                "type": "diff",
                "artifact_id": aid,
                "status": "succeeded",
                "tool_name": "artifact-diff",
                "tool_version": DIFF_TOOL_VERSION,
                "policy_version_id": policy["id"],
                "coverage": {
                    "outcome": "completed",
                    "stage_name": "diff",
                    "complete": True,
                    "full_review_required": False,
                    "current_tree_sha256": artifact["tree_sha256"],
                    "requested_base_artifact_id": artifact.get("base_artifact_id"),
                    "compared_base_artifact_id": None,
                },
            }
        )
        orchestrator = ReviewOrchestrator(repo, external_review_settings=_external_settings())
        reconcile_out = await orchestrator.reconcile(aid)
        assert len(reconcile_out.enqueued_job_ids) == 1
        req_row = (await repo.list_external_review_requests(aid))[0]
        wire_req = ReviewRequest.model_validate_json(req_row["request_body"])
        assert {t.name for t in wire_req.technical_context.runtime_targets} == {
            "runtime:4.26.5:python-3.12",
            SHADOW_STAGE,
        }

        runner = ArtifactJobRunner(
            repository=repo,
            storage=storage,
            prechecker=ArchivePrechecker(load_settings({}).artifacts),
            worker_id="worker",
            lease_seconds=60,
            poll_seconds=1,
            advanced_review_enabled=True,
            external_review_settings=_external_settings(),
        )
        if already_dispatched:
            await repo.update_external_review_request(
                req_row["request_id"],
                expected_state="active",
                fields={"phase": "queued", "queued_at": datetime.now(UTC)},
            )

        actor = {"id": "admin", "role": "admin"}
        reason = "人工核对"
        archive_sha256 = stored.sha256
        confirmed = True
        await repo.review_action(
            aid,
            action="manual_approve",
            idempotency_key="approve",
            actor=actor,
            reason=reason,
            archive_sha256=archive_sha256,
            confirmed=confirmed,
        )
        closed_req = await repo.get_external_review_request(req_row["request_id"])
        assert closed_req is not None and closed_req["request_state"] == "terminal"
        jobs = await repo.claim_jobs("worker", 10, 60)
        await runner._execute(next(j for j in jobs if j["type"] == "publish"))
        published = await repo.get_artifact(aid)
        assert published is not None
        assert published["publication_status"] == "published"
        published_object = await storage.stat_published(published["published_key"])
        assert published_object is not None
        assert published_object.sha256 == stored.sha256
        before = (
            await repo.list_review_decisions(aid),
            list(repo.outbox),
            published["review_coverage"],
        )

        # Even if a late shadow runtime check fails in external review evidence, published state and RoutingEvaluator stay unaffected.
        now = datetime.now(UTC)
        fixed_target = next(
            t for t in wire_req.technical_context.runtime_targets if t.role == "fixed"
        )
        shadow_target = next(
            t for t in wire_req.technical_context.runtime_targets if t.role == "shadow"
        )
        shadow_fail_report = ReviewReport.model_validate(
            {
                "schema_version": "1.2",
                "request_id": req_row["request_id"],
                "attempt": req_row["attempt"],
                "artifact_id": aid,
                "policy_version_id": policy["id"],
                "archive_sha256": stored.sha256,
                "sequence": 1,
                "status": "degraded",
                "error_code": "runtime_image_unavailable",
                "engine": {
                    "name": "astrbot-external-reviewer",
                    "version": "1.2.0",
                    "snapshot": {"meta": {}},
                },
                "started_at": (now - timedelta(seconds=5)).isoformat(),
                "completed_at": now.isoformat(),
                "source_verification": {
                    "archive_sha256": stored.sha256,
                    "tree_sha256": "a" * 64,
                    "archive_size_bytes": len(archive),
                    "scope": "full",
                },
                "checks": [
                    {
                        "id": "archive_verify",
                        "status": "completed",
                        "duration_ms": 10,
                        "version": "archive-verify-1.0.0",
                        "reason": "",
                        "evidence": {
                            "meta": {},
                            "scope": "full",
                            "archive_sha256": stored.sha256,
                            "tree_sha256": "a" * 64,
                            "archive_size_bytes": len(archive),
                            "changed_path_count": 0,
                            "changed_paths": [],
                        },
                    },
                    {
                        "id": "static_ast_graph",
                        "status": "completed",
                        "duration_ms": 20,
                        "version": "static-v3",
                        "reason": "",
                        "evidence": {
                            "meta": {},
                            "static": {
                                "ruleset_version": "py-rules-v3",
                                "scanned_file_count": 2,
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
                    {
                        "id": "runtime",
                        "status": "completed",
                        "duration_ms": 50,
                        "version": "runtime-v1",
                        "reason": "",
                        "target": fixed_target.model_dump(mode="json"),
                        "evidence": {
                            "meta": {},
                            "install": "passed",
                            "smoke": "passed",
                            "network": "passed",
                            "violation_count": 0,
                            "container_image_digest": DIGEST,
                            "astrbot_version": fixed_target.astrbot,
                            "python_version": fixed_target.python,
                            "resolved_python_version": "3.12.7",
                            "install_profile": "pypi-only-v1",
                            "smoke_profile": "none",
                            "sbom_sha256": "f" * 64,
                        },
                    },
                    {
                        "id": "osv_dependency",
                        "status": "completed",
                        "duration_ms": 20,
                        "version": "osv-v1",
                        "reason": "",
                        "target": fixed_target.model_dump(mode="json"),
                        "evidence": {
                            "meta": {},
                            "advisory_source": "osv-mirror-2026-12",
                            "advisory_generated_at": (now - timedelta(hours=1)).isoformat(),
                            "advisory_sha256": "1" * 64,
                            "sbom_sha256": "f" * 64,
                            "package_count": 1,
                        },
                    },
                    {
                        "id": "runtime",
                        "status": "failed",
                        "duration_ms": 50,
                        "version": "runtime-v1",
                        "reason": "runtime_image_unavailable",
                        "target": shadow_target.model_dump(mode="json"),
                        "evidence": {
                            "meta": {},
                            "install": "skipped",
                            "smoke": "skipped",
                            "network": "unknown",
                            "container_image_digest": DIGEST,
                            "astrbot_version": shadow_target.astrbot,
                            "python_version": shadow_target.python,
                            "resolved_python_version": shadow_target.python,
                            "install_profile": "pypi-only-v1",
                            "smoke_profile": "none",
                        },
                    },
                    {
                        "id": "osv_dependency",
                        "status": "skipped",
                        "duration_ms": 0,
                        "version": "osv-v1",
                        "reason": "upstream_runtime_failed",
                        "target": shadow_target.model_dump(mode="json"),
                        "evidence": {
                            "meta": {},
                            "package_count": 0,
                            "advisory_source": "",
                            "advisory_sha256": "",
                            "sbom_sha256": "f" * 64,
                        },
                    },
                ],
                "coverage": {
                    "required_checks": ["archive_verify", "static_ast_graph", "runtime"],
                    "completed": ["archive_verify", "static_ast_graph"],
                    "blocked": [],
                    "skipped": ["osv_dependency"],
                    "degraded": [],
                    "failed": ["runtime"],
                    "complete": False,
                    "targets": [
                        {
                            "target": fixed_target.model_dump(mode="json"),
                            "checks": {"runtime": "completed", "osv_dependency": "completed"},
                        },
                        {
                            "target": shadow_target.model_dump(mode="json"),
                            "checks": {"runtime": "failed", "osv_dependency": "skipped"},
                        },
                    ],
                },
                "findings": [
                    {
                        "check_id": "runtime",
                        "target": shadow_target.model_dump(mode="json"),
                        "rule_id": "SHADOW001",
                        "severity": "critical",
                        "category": "runtime_probe",
                        "deterministic": True,
                        "message": "Shadow runtime failed",
                        "path": "main.py",
                        "line_start": 1,
                        "line_end": 1,
                    }
                ],
                "suggested_category": "other",
                "risk_level": "info",
                "recommendation": "manual_review",
                "summary": "Fixed completed, shadow failed",
                "key_points": ["Shadow ignored"],
            }
        )
        evidence = materialize_review_report(
            report=shadow_fail_report,
            request_row=req_row,
            artifact=published,
            policy=parse_review_policy(data),
            artifact_files=[],
            precheck_selection_data=selection,
        )
        # Re-open or test routing evaluator directly with shadow failure run & finding:
        evaluation = RoutingEvaluator().evaluate(
            artifact={**published, "repo_version": "v1.0.0", "review_status": "scanning"},
            policy=parse_review_policy(data),
            runs=[*(await repo.list_review_runs(aid, include_shadow=True)), *evidence.runs],
            findings=evidence.findings,
        )
        assert evaluation.kind == RouteKind.MANUAL_REVIEW
        assert evaluation.complete is True
        after = await repo.get_artifact(aid)
        assert after is not None
        assert (after["review_status"], after["publication_status"]) == ("approved", "published")
        assert before == (
            await repo.list_review_decisions(aid),
            list(repo.outbox),
            after["review_coverage"],
        )
        after_object = await storage.stat_published(after["published_key"])
        assert after_object is not None
        assert after_object.sha256 == stored.sha256

    asyncio.run(scenario())
