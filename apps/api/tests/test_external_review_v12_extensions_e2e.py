"""Live PostgreSQL/Redis/HTTP E2E tests for v1.2 review extensions."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.artifacts.external_review_contract import (
    ArchiveVerifyCheck,
    CheckResult,
    DecisionModelCheck,
    EgressObservationCheck,
    OcrDeepReviewCheck,
    OsvDependencyCheck,
    PyrightTypecheckCheck,
    ReviewReport,
    ReviewRequest,
    ReviewerHeartbeat,
    RuntimeCheck,
    StaticAstGraphCheck,
    TriageSmallLlmCheck,
    YaraOfflineCheck,
)
from app.artifacts.policy import parse_review_policy
from app.artifacts.policy_service import check_external_reviewer_readiness
from app.artifacts.schemas import (
    ArtifactDetailResponse,
    ReviewFindingListResponse,
    ReviewRunListResponse,
    ReviewOperationsResponse,
)
from external_review_peer import LocalExternalReviewPeer, _build_coverage, build_outcome_report
from test_external_review_e2e_protocol import (
    _wall_ts,
    generate_test_keypair,
    open_e2e_harness,
)
from test_external_review_e2e_queue_routing import (
    _MULTILINE_SAFE_SOURCE,
    _auto_approve_policy_payload,
)

pytestmark = pytest.mark.integration


def _policy_payload(
    *,
    manual_review_at: str = "medium",
    deterministic_reject_at: str = "high",
) -> dict[str, Any]:
    payload = _auto_approve_policy_payload()
    payload["required_stages"] = [
        "archive_verify",
        "static",
        "runtime",
        "dependency",
        "triage_small_llm",
    ]
    payload["ocr"] = {"mode": "optional", "min_skip_confidence": 0.95}
    payload["routing"]["manual_review_at"] = manual_review_at
    payload["routing"]["deterministic_reject_at"] = deterministic_reject_at
    return payload


def _pyright_check(status: str) -> dict[str, Any]:
    return {
        "id": "pyright_typecheck",
        "status": status,
        "duration_ms": 1450,
        "version": "pyright-1.1.410",
        "reason": "" if status == "completed" else f"pyright_{status}",
        "evidence": {
            "mode": "basic",
            "config_source": "default_basic",
            "venv_mode": "runtime_venv",
            "checked_file_count": 6,
            "error_count": 2,
            "warning_count": 3,
            "information_count": 4,
            "truncated": False,
            "config_warnings": ["strict config relaxed to basic"],
        },
    }


def _report_with_pyright_and_osv(
    wire: ReviewRequest,
    *,
    now: datetime,
    pyright_status: str = "completed",
    include_pyright: bool = True,
    main_path: str = "main.py",
    main_sha256: str,
    osv_findings: list[dict[str, Any]] | None = None,
    osv_counts: dict[str, int] | None = None,
) -> ReviewReport:
    base = build_outcome_report(
        "clean_pass",
        request=wire,
        scope="full",
        sequence=2,
        now=now,
        finding_file_sha256=main_sha256,
    )
    data = base.model_dump(mode="json")
    osv_target: dict[str, Any] | None = None
    for check in data["checks"]:
        if check["id"] == "osv_dependency":
            if osv_target is None:
                osv_target = copy.deepcopy(check["target"])
            if osv_counts is not None:
                check["evidence"].update(osv_counts)

    if include_pyright:
        data["checks"].append(_pyright_check(pyright_status))
        data["findings"].append(
            {
                "check_id": "pyright_typecheck",
                "rule_id": "reportGeneralTypeIssues",
                "severity": "info",
                "category": "typecheck",
                "message": f"Pyright side check {pyright_status} informational item.",
                "suggestion": "",
                "path": main_path,
                "line_start": 1,
                "line_end": 1,
                "file_sha256": main_sha256,
                "evidence_excerpt": "",
                "deterministic": True,
                "confidence": None,
            }
        )

    if osv_findings:
        assert osv_target is not None
        for spec in osv_findings:
            origin = spec.get("dependency_origin")
            item: dict[str, Any] = {
                "check_id": "osv_dependency",
                "rule_id": spec["rule_id"],
                "severity": spec["severity"],
                "category": "dependency",
                "message": f"OSV advisory {spec['rule_id']} for pillow/requests.",
                "suggestion": "",
                "deterministic": True,
                "target": copy.deepcopy(osv_target),
                "advisory_id": spec["rule_id"],
                "package_name": "pillow" if origin == "framework" else "requests",
                "package_version": "13.0.0" if origin == "framework" else "2.31.0",
            }
            if origin is not None:
                item["dependency_origin"] = origin
            data["findings"].append(item)

    cov = data["coverage"]
    for bucket in ("completed", "blocked", "skipped", "degraded", "failed"):
        cov[bucket] = list(dict.fromkeys(c["id"] for c in data["checks"] if c["status"] == bucket))
    cov["complete"] = all(r in cov["completed"] for r in cov["required_checks"])
    return ReviewReport.model_validate(data)


def _parse_check_results(items: list[dict[str, Any]]) -> list[CheckResult]:
    parsed: list[CheckResult] = []
    for item in items:
        check_id = item.get("id")
        if check_id == "archive_verify":
            parsed.append(ArchiveVerifyCheck.model_validate(item))
        elif check_id == "static_ast_graph":
            parsed.append(StaticAstGraphCheck.model_validate(item))
        elif check_id == "yara_offline":
            parsed.append(YaraOfflineCheck.model_validate(item))
        elif check_id == "runtime":
            parsed.append(RuntimeCheck.model_validate(item))
        elif check_id == "osv_dependency":
            parsed.append(OsvDependencyCheck.model_validate(item))
        elif check_id == "egress_observation":
            parsed.append(EgressObservationCheck.model_validate(item))
        elif check_id == "decision_model":
            parsed.append(DecisionModelCheck.model_validate(item))
        elif check_id == "triage_small_llm":
            parsed.append(TriageSmallLlmCheck.model_validate(item))
        elif check_id == "ocr_deep_review":
            parsed.append(OcrDeepReviewCheck.model_validate(item))
        elif check_id == "pyright_typecheck":
            parsed.append(PyrightTypecheckCheck.model_validate(item))
        else:
            raise AssertionError(f"Unknown check id: {check_id!r}")
    return parsed


def _queue_timeout_report(
    wire: ReviewRequest,
    *,
    sequence: int,
    now: datetime,
) -> ReviewReport:
    base = build_outcome_report(
        "clean_pass",
        request=wire,
        scope="full",
        sequence=sequence,
        now=now,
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
    data["checks"] = checks
    data["status"] = "failed"
    data["error_code"] = "queue_timeout"
    data.pop("started_at", None)
    data["completed_at"] = now.isoformat()
    data["source_verification"] = {
        "archive_sha256": None,
        "tree_sha256": None,
        "archive_size_bytes": None,
        "base_archive_sha256": None,
        "base_tree_sha256": None,
        "scope": "unverified",
    }
    data["findings"] = []
    data["recommendation"] = "manual_review"
    data["summary"] = "Reviewer queue deadline elapsed before the request dequeued."
    parsed_checks = _parse_check_results(checks)
    assert base.coverage is not None
    data["coverage"] = _build_coverage(base.coverage.required_checks, parsed_checks).model_dump(
        mode="json"
    )
    return ReviewReport.model_validate(data)


async def _first_py_file(h: Any, artifact_id: str) -> tuple[str, str]:
    row = await h.admin_conn.fetchrow(
        "SELECT path, sha256 FROM artifact_files WHERE artifact_id = $1 "
        "AND path LIKE '%.py' ORDER BY CASE WHEN path = 'main.py' THEN 0 ELSE 1 END, path LIMIT 1",
        artifact_id,
    )
    assert row is not None
    return str(row["path"]), str(row["sha256"])


async def _routing_runs(h: Any, artifact_id: str) -> list[dict[str, Any]]:
    runs = await h.worker_repo.list_review_runs(artifact_id, include_shadow=True)
    return [r for r in runs if r["type"] == "routing"]


def test_e2e_queue_timeout_report_preserves_started_at_without_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(
            tmp_path,
            monkeypatch,
            capacity=3,
            max_attempts=2,
            extra_env={
                "EXTERNAL_REVIEW_QUEUE_TIMEOUT_SECONDS": "1200",
                "EXTERNAL_REVIEW_EXECUTION_TIMEOUT_SECONDS": "600",
                "EXTERNAL_REVIEW_TOTAL_DEADLINE_SECONDS": "1800",
            },
        ) as h:
            await h.activate_compatible_policy(policy_payload=_policy_payload())

            # A. 回调：从未出队，started_at 省略；落库后仍为 NULL，不自动重派，转人工。
            _, art_a, _ = await h.register_and_upload(
                version="v1.0.0", main_source=_MULTILINE_SAFE_SOURCE
            )
            req_a = await h.drive_to_dispatched(art_a["id"])
            req_a_id = req_a["request_id"]
            db_before_a = await h.admin_conn.fetchrow(
                "SELECT started_at, phase FROM external_review_requests WHERE request_id = $1",
                req_a_id,
            )
            assert db_before_a is not None and db_before_a["started_at"] is None
            state_a = h.peer.get_request_state(req_a_id)
            assert state_a is not None
            qt_a = _queue_timeout_report(state_a.request, sequence=2, now=h.clock.now())
            wire_dump_a = qt_a.model_dump(mode="json")
            assert "started_at" not in wire_dump_a

            cb_a = await h.peer.send_callback(
                qt_a,
                request_id=req_a_id,
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb_a.status_code == 200, cb_a.text
            assert cb_a.json()["applied"] is True, cb_a.text
            await h.run_jobs_until_idle()

            db_after_a = await h.admin_conn.fetchrow(
                "SELECT started_at, phase, request_state, terminal_status, terminal_reason "
                "FROM external_review_requests WHERE request_id = $1",
                req_a_id,
            )
            assert db_after_a is not None
            assert db_after_a["started_at"] is None
            assert db_after_a["request_state"] == "terminal"
            assert db_after_a["terminal_status"] == "failed"
            assert db_after_a["terminal_reason"] == "queue_timeout"
            all_reqs_a = await h.worker_repo.list_external_review_requests(art_a["id"])
            assert len(all_reqs_a) == 1
            assert int(all_reqs_a[0]["attempt"]) == 1
            art_a_done = await h.worker_repo.get_artifact(art_a["id"])
            assert art_a_done is not None
            assert art_a_done["review_status"] == "pending_review"

            runs_a = await h.worker_repo.list_review_runs(art_a["id"], include_shadow=True)
            external_runs_a = [
                r for r in runs_a if r["type"] not in {"precheck", "diff", "routing"}
            ]
            assert external_runs_a
            assert all(r["started_at"] is None for r in external_runs_a)

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["developer"],
                trust_env=False,
                timeout=10.0,
            ) as client:
                resp_a = await client.get(f"/v1/artifacts/{art_a['id']}")
            assert resp_a.status_code == 200, resp_a.text
            detail_a = ArtifactDetailResponse.model_validate(resp_a.json())
            assert detail_a.external_review is not None
            assert detail_a.external_review.started_at is None
            assert detail_a.external_review.terminal_reason == "queue_timeout"

            # B. 回调：请求已有 started_at，终态报告省略 started_at 时绝不覆写或清空。
            _, art_b, _ = await h.register_and_upload(
                version="v1.1.0",
                main_source=_MULTILINE_SAFE_SOURCE,
                existing_plugin_id=art_a["plugin_id"],
            )
            req_b = await h.drive_to_dispatched(art_b["id"])
            req_b_id = req_b["request_id"]
            started_row = await h.admin_conn.fetchrow(
                "UPDATE external_review_requests SET started_at = queued_at + interval '1 second' "
                "WHERE request_id = $1 RETURNING started_at",
                req_b_id,
            )
            assert started_row is not None
            prior_started = started_row["started_at"]
            state_b = h.peer.get_request_state(req_b_id)
            assert state_b is not None
            qt_b = _queue_timeout_report(state_b.request, sequence=2, now=h.clock.now())
            cb_b = await h.peer.send_callback(
                qt_b,
                request_id=req_b_id,
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb_b.status_code == 200 and cb_b.json()["applied"] is True, cb_b.text
            await h.run_jobs_until_idle()

            db_after_b = await h.admin_conn.fetchrow(
                "SELECT started_at, request_state, terminal_reason "
                "FROM external_review_requests WHERE request_id = $1",
                req_b_id,
            )
            assert db_after_b is not None
            assert db_after_b["started_at"] is not None
            assert abs((db_after_b["started_at"] - prior_started).total_seconds()) < 0.001
            assert db_after_b["terminal_reason"] == "queue_timeout"
            assert len(await h.worker_repo.list_external_review_requests(art_b["id"])) == 1
            art_b_done = await h.worker_repo.get_artifact(art_b["id"])
            assert art_b_done is not None and art_b_done["review_status"] == "pending_review"

            # C. 补查：peer 对签名 GET reconcile 返回 started_at 省略的 queue_timeout 终态。
            _, art_c, _ = await h.register_and_upload(
                version="v1.2.0",
                main_source=_MULTILINE_SAFE_SOURCE,
                existing_plugin_id=art_a["plugin_id"],
            )
            req_c = await h.drive_to_dispatched(art_c["id"])
            req_c_id = req_c["request_id"]
            state_c = h.peer.get_request_state(req_c_id)
            assert state_c is not None
            qt_c = _queue_timeout_report(state_c.request, sequence=2, now=h.clock.now())
            h.peer.reconcile_overrides[req_c_id] = lambda rid: qt_c
            # 让请求按数据库墙钟也满足心跳失联与补查到期的条件，同时远离 queue_timeout 期限。
            await h.admin_conn.execute(
                "UPDATE external_review_requests "
                "SET last_heartbeat_at = now() - interval '10 minutes', "
                "    next_reconcile_at = now() - interval '10 seconds' "
                "WHERE request_id = $1",
                req_c_id,
            )
            h.clock.advance(5)
            reconciles_before = len(h.peer.received_reconciles)
            await h.run_jobs_until_idle(max_steps=40)

            assert any(
                item["request_id"] == req_c_id and item["outcome"] == "override_200"
                for item in h.peer.received_reconciles[reconciles_before:]
            )
            db_after_c = await h.admin_conn.fetchrow(
                "SELECT started_at, request_state, terminal_status, terminal_reason "
                "FROM external_review_requests WHERE request_id = $1",
                req_c_id,
            )
            assert db_after_c is not None
            assert db_after_c["started_at"] is None
            assert db_after_c["request_state"] == "terminal"
            assert db_after_c["terminal_status"] == "failed"
            assert db_after_c["terminal_reason"] == "queue_timeout"
            assert len(await h.worker_repo.list_external_review_requests(art_c["id"])) == 1
            art_c_done = await h.worker_repo.get_artifact(art_c["id"])
            assert art_c_done is not None
            assert art_c_done["review_status"] == "pending_review"
            runs_c = await h.worker_repo.list_review_runs(art_c["id"], include_shadow=True)
            assert all(
                r["started_at"] is None
                for r in runs_c
                if r["type"] not in {"precheck", "diff", "routing"}
            )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("pyright_status", "origin_mode", "expected_status", "expected_route"),
    [
        ("completed", "none", "approved", "auto_approve"),
        ("degraded", "none", "approved", "auto_approve"),
        ("failed", "framework", "approved", "auto_approve"),
        ("completed", "plugin", "pending_review", "manual_review"),
        ("completed", "unlabeled", "pending_review", "manual_review"),
        ("completed", "plugin_high", "rejected", "auto_reject"),
    ],
)
def test_e2e_pyright_and_dependency_origin_routing_on_postgres(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pyright_status: str,
    origin_mode: str,
    expected_status: str,
    expected_route: str,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(
            tmp_path,
            monkeypatch,
            capacity=2,
            max_attempts=2,
            extra_env={"ARTIFACT_AUTO_APPROVE_ENABLED": "true"},
        ) as h:
            await h.activate_compatible_policy(policy_payload=_policy_payload())
            # 迁移 029 的真实 CHECK 约束已在隔离 PG schema 生效。
            constraint_def = await h.admin_conn.fetchval(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'review_runs_type_check' "
                "AND conrelid = 'review_runs'::regclass"
            )
            assert constraint_def is not None and "pyright_typecheck" in constraint_def

            _, art_init, _ = await h.register_and_upload(
                version="v2.0.0", main_source=_MULTILINE_SAFE_SOURCE
            )
            artifact_id = art_init["id"]
            req = await h.drive_to_dispatched(artifact_id)
            state = h.peer.get_request_state(req["request_id"])
            assert state is not None

            main_path, main_sha = await _first_py_file(h, artifact_id)
            osv_findings: list[dict[str, Any]] = []
            if origin_mode == "framework":
                osv_findings = [
                    {
                        "rule_id": "GHSA-rr9w-vmjp-9cg9",
                        "severity": "medium",
                        "dependency_origin": "framework",
                    },
                    {
                        "rule_id": "GHSA-fw-high",
                        "severity": "high",
                        "dependency_origin": "framework",
                    },
                ]
            elif origin_mode == "plugin":
                osv_findings = [
                    {
                        "rule_id": "GHSA-pg-medium",
                        "severity": "medium",
                        "dependency_origin": "plugin",
                    }
                ]
            elif origin_mode == "unlabeled":
                osv_findings = [
                    {
                        "rule_id": "GHSA-unlabeled-medium",
                        "severity": "medium",
                    }
                ]
            elif origin_mode == "plugin_high":
                osv_findings = [
                    {
                        "rule_id": "GHSA-pg-high",
                        "severity": "high",
                        "dependency_origin": "plugin",
                    }
                ]

            osv_counts = {
                "framework_package_count": 11,
                "plugin_package_count": 29,
                "vulnerability_count": len(osv_findings),
                "framework_vulnerability_count": sum(
                    1 for item in osv_findings if item.get("dependency_origin") == "framework"
                ),
                "plugin_vulnerability_count": sum(
                    1 for item in osv_findings if item.get("dependency_origin") != "framework"
                ),
            }
            report = _report_with_pyright_and_osv(
                state.request,
                now=h.clock.now(),
                pyright_status=pyright_status,
                main_path=main_path,
                main_sha256=main_sha,
                osv_findings=osv_findings,
                osv_counts=osv_counts,
            )
            cb = await h.peer.send_callback(
                report,
                request_id=req["request_id"],
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb.status_code == 200, cb.text
            assert cb.json()["applied"] is True, cb.text
            await h.run_jobs_until_idle(max_steps=40)

            art_row = await h.admin_conn.fetchrow(
                "SELECT review_status, publication_status, risk_level FROM plugin_artifacts WHERE id = $1",
                artifact_id,
            )
            assert art_row is not None
            assert art_row["review_status"] == expected_status, (
                origin_mode,
                pyright_status,
                dict(art_row),
            )
            if expected_route == "auto_approve":
                assert art_row["publication_status"] == "published"

            runs = await h.worker_repo.list_review_runs(artifact_id, include_shadow=True)
            py_runs = [r for r in runs if r["type"] == "pyright_typecheck"]
            assert len(py_runs) == 1
            py_run = py_runs[0]
            assert py_run["tool_name"] == "pyright"
            for container in (py_run["coverage"], py_run["raw_result"]):
                assert container["checked_file_count"] == 6
                assert container["error_count"] == 2
                assert container["warning_count"] == 3
                assert container["information_count"] == 4
                assert container["config_warnings"] == ["strict config relaxed to basic"]
                assert container["stage_name"] == "pyright_typecheck"
                assert container["mode"] == "basic"
            expected_outcome = (
                "completed"
                if pyright_status == "completed"
                else "degraded"
                if pyright_status == "degraded"
                else "failed"
            )
            assert py_run["coverage"]["outcome"] == expected_outcome

            route_runs = await _routing_runs(h, artifact_id)
            assert route_runs
            latest_route_run = max(route_runs, key=lambda r: str(r["created_at"]))
            route_cov = latest_route_run["coverage"]
            assert route_cov["route"] == expected_route
            assert all(
                unit["run_type"] != "pyright_typecheck" for unit in route_cov["required_units"]
            )
            assert str(py_run["id"]) not in route_cov["input_run_ids"]
            assert "pyright_typecheck" not in route_cov["missing_units"]

            if expected_route == "auto_approve":
                assert route_cov["complete"] is True
                assert route_cov["finding_summary"]["framework_baseline_count"] >= 0

            # 工作台的 3 个真实 HTTP 端点均通过公开 Pydantic schema 校验并保留侧照/框架发现。
            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["developer"],
                trust_env=False,
                timeout=10.0,
            ) as client:
                detail_resp = await client.get(f"/v1/artifacts/{artifact_id}")
                runs_resp = await client.get(f"/v1/artifacts/{artifact_id}/runs")
                findings_resp = await client.get(f"/v1/artifacts/{artifact_id}/findings")

            assert detail_resp.status_code == 200, detail_resp.text
            assert runs_resp.status_code == 200, runs_resp.text
            assert findings_resp.status_code == 200, findings_resp.text
            detail_model = ArtifactDetailResponse.model_validate(detail_resp.json())
            runs_model = ReviewRunListResponse.model_validate(runs_resp.json())
            findings_model = ReviewFindingListResponse.model_validate(findings_resp.json())

            allowed_meta_keys = {
                "check_id",
                "origin",
                "framework_baseline",
                "advisory_side_check",
            }
            detail_findings_raw = detail_resp.json()["findings"]
            list_findings_raw = findings_resp.json()["items"]
            for collection in (detail_findings_raw, list_findings_raw):
                assert collection
                for item in collection:
                    assert "correlation" not in item
                    assert set(item["metadata"]) <= allowed_meta_keys
                    assert "external_review" not in item["metadata"]
                    assert "dependency" not in item["metadata"]
            py_raw_finding = next(
                f for f in list_findings_raw if f["rule_id"] == "reportGeneralTypeIssues"
            )
            assert py_raw_finding["metadata"]["check_id"] == "pyright_typecheck"
            assert py_raw_finding["metadata"]["advisory_side_check"] is True

            pub_py_runs = [r for r in runs_model.items if r.type == "pyright_typecheck"]
            assert len(pub_py_runs) == 1
            assert pub_py_runs[0].label == "静态类型侧照（不参与审核）"
            assert pub_py_runs[0].advisory is True
            detail_py_runs = [r for r in detail_model.runs if r.type == "pyright_typecheck"]
            assert len(detail_py_runs) == 1
            assert detail_py_runs[0].label == "静态类型侧照（不参与审核）"
            if expected_route == "auto_approve":
                assert detail_model.external_review is not None
                assert not any(
                    reason.startswith("pyright")
                    for reason in detail_model.external_review.degradation_reasons
                )

            pub_py_findings = [
                f for f in findings_model.items if f.rule_id == "reportGeneralTypeIssues"
            ]
            assert len(pub_py_findings) == 1
            assert pub_py_findings[0].severity == "info"

            stored_findings = await h.worker_repo.list_findings(artifact_id)
            py_stored = [f for f in stored_findings if f["rule_id"] == "reportGeneralTypeIssues"]
            assert len(py_stored) == 1 and py_stored[0]["severity"] == "info"
            assert py_stored[0]["metadata"]["advisory_side_check"] is True

            if origin_mode == "framework":
                assert route_cov["finding_summary"]["framework_baseline_count"] == 2
                assert route_cov["finding_summary"]["deterministic_blocker_count"] == 0
                assert route_cov["finding_summary"]["manual_count"] == 0
                assert route_cov["risk_level"] == "none"
                assert art_row["risk_level"] in {"none", ""}
                fw_rules = {"GHSA-rr9w-vmjp-9cg9", "GHSA-fw-high"}
                pub_fw = [f for f in findings_model.items if f.rule_id in fw_rules]
                assert {f.rule_id for f in pub_fw} == fw_rules  # 工作台仍可见
                raw_fw = [f for f in list_findings_raw if f["rule_id"] in fw_rules]
                assert len(raw_fw) == 2
                assert all(
                    f["metadata"].get("origin") == "framework"
                    and f["metadata"].get("framework_baseline") is True
                    for f in raw_fw
                )
                detail_fw = [f for f in detail_findings_raw if f["rule_id"] in fw_rules]
                assert len(detail_fw) == 2
                assert all(
                    f["metadata"].get("origin") == "framework"
                    and f["metadata"].get("framework_baseline") is True
                    for f in detail_fw
                )
                stored_fw = [f for f in stored_findings if f["rule_id"] in fw_rules]
                assert len(stored_fw) == 2
                assert all(f["metadata"]["origin"] == "framework" for f in stored_fw)
                dep_runs = [r for r in runs if r["type"] == "dependency"]
                assert any(
                    r["coverage"].get("framework_package_count") == 11
                    and r["raw_result"].get("plugin_package_count") == 29
                    for r in dep_runs
                )
            elif origin_mode in {"plugin", "unlabeled", "plugin_high"}:
                assert route_cov["finding_summary"]["framework_baseline_count"] == 0

    asyncio.run(scenario())


def test_e2e_signed_heartbeats_single_instance_readiness_in_postgres(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        rev_b_key = generate_test_keypair("rev-b-k1")
        rev_b_id = "rev-ext-e2e-b"

        async with open_e2e_harness(
            tmp_path,
            monkeypatch,
            capacity=2,
            extra_peer_public_keys={rev_b_id: {"rev-k1": rev_b_key.public_pem}},
        ) as h:
            real_now = datetime.now(UTC)
            tools_full = {
                "reviewer": "1.2.0",
                "static": "1.0",
                "yara": "4.5.1",
                "osv": "0.9.2",
                "pyright": "1.1.410",
            }

            # A 只有 yara/static，缺 osv；B 只有 osv，缺 yara。两次心跳都走真实签名 HTTP + Redis nonce + PG。
            hb_a = await h.peer.send_heartbeat(
                ready=True,
                instance_id="inst-a",
                tool_versions={"reviewer": "1.2.0", "static": "1.0", "yara": "4.5.1"},
                ruleset_updated_at=real_now - timedelta(minutes=10),
                component_data_updated_at={"yara_offline": real_now - timedelta(minutes=3)},
                sampled_at=real_now,
                timestamp_override=_wall_ts(),
            )
            assert hb_a.status_code == 200 and hb_a.json()["applied"] is True, hb_a.text

            peer_b = LocalExternalReviewPeer(
                market_public_keys=h.peer.market_public_keys,
                reviewer_keys={"rev-k1": rev_b_key},
                reviewer_id=rev_b_id,
                capacity=2,
                market_base_url=h.market.base_url,
                active_reviewer_key_id="rev-k1",
                clock=h.clock,
            )
            hb_b = await peer_b.send_heartbeat(
                ready=True,
                instance_id="inst-b",
                tool_versions={"reviewer": "1.2.0", "osv": "0.9.2"},
                ruleset_updated_at=real_now - timedelta(minutes=10),
                component_data_updated_at={"osv": real_now - timedelta(minutes=4)},
                sampled_at=datetime.now(UTC),
                timestamp_override=_wall_ts(),
            )
            assert hb_b.status_code == 200 and hb_b.json()["applied"] is True, hb_b.text

            policy = parse_review_policy(
                {
                    "schema_version": "1",
                    "required_stages": ["static", "yara", "dependency"],
                    "runtime_targets": [],
                    "limits": {
                        "cpu": 1,
                        "memory_mb": 768,
                        "pids": 128,
                        "timeout_seconds": 120,
                    },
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

            issues_split = await check_external_reviewer_readiness(
                h.worker_repo, policy, reviewer_id=h.reviewer_id
            )
            codes_split = [item["code"] for item in issues_split]
            assert len(codes_split) == 1
            assert codes_split[0] in {"osv_dependency_missing", "yara_offline_missing"}

            # 直接核对 PG JSONB 存储的组件字段（data_updated_at 与 data_updated_at_independent）。
            stored_rows = await h.admin_conn.fetch(
                "SELECT worker_id, components, ruleset_updated_at FROM review_worker_heartbeats "
                "WHERE worker_kind = 'external_reviewer' ORDER BY worker_id"
            )
            assert len(stored_rows) == 2
            row_a = next(r for r in stored_rows if r["worker_id"] == h.reviewer_id)
            comps_a = row_a["components"]
            assert comps_a["yara_offline"]["data_updated_at_independent"] is True

            # B 升级为完整单实例：各组件时间戳独立新鲜，即便 ruleset_updated_at 过期 72h 也通过。
            hb_b_full = await peer_b.send_heartbeat(
                ready=True,
                instance_id="inst-b",
                tool_versions=tools_full,
                ruleset_updated_at=datetime.now(UTC) - timedelta(hours=72),
                component_data_updated_at={
                    "yara_offline": datetime.now(UTC) - timedelta(minutes=5),
                    "pyright_typecheck": datetime.now(UTC) - timedelta(minutes=7),
                    "osv_dependency": datetime.now(UTC) - timedelta(minutes=6),
                },
                sampled_at=datetime.now(UTC),
                timestamp_override=_wall_ts(),
            )
            assert hb_b_full.status_code == 200 and hb_b_full.json()["applied"] is True, (
                hb_b_full.text
            )
            assert (
                await check_external_reviewer_readiness(h.worker_repo, policy, reviewer_id=rev_b_id)
                == []
            )
            # 目标 A 仍缺 osv，即使 B 完整也不能借 B 的能力激活目标 A 的策略。
            target_a_issues = await check_external_reviewer_readiness(
                h.worker_repo, policy, reviewer_id=h.reviewer_id
            )
            assert [item["code"] for item in target_a_issues] == ["osv_dependency_missing"]
            assert (
                h.worker_app.state.artifact_runtime.config.external_review.reviewer_id
                == h.reviewer_id
            )
            runtime_target_issues = (
                await h.worker_app.state.artifact_runtime.review_policy_readiness_issues(policy)
            )
            assert "osv_dependency_missing" in {item["code"] for item in runtime_target_issues}

            # 核对 pyright_typecheck 组件也写进了 PG，并带 pyright 时间戳。
            row_b = await h.admin_conn.fetchrow(
                "SELECT components FROM review_worker_heartbeats WHERE worker_id = $1",
                rev_b_id,
            )
            assert row_b is not None
            comps_b = row_b["components"]
            assert "pyright_typecheck" in comps_b
            assert comps_b["pyright_typecheck"]["data_updated_at_independent"] is True
            assert comps_b["pyright_typecheck"]["version"] == "1.1.410"

            # B 发送非空 component_data_updated_at 但漏掉 osv_dependency：不得回退本行新鲜 ruleset_updated_at。
            hb_b_partial = await peer_b.send_heartbeat(
                ready=True,
                instance_id="inst-b",
                tool_versions=tools_full,
                ruleset_updated_at=datetime.now(UTC) - timedelta(minutes=1),
                component_data_updated_at={
                    "yara_offline": datetime.now(UTC) - timedelta(minutes=2)
                },
                sampled_at=datetime.now(UTC),
                timestamp_override=_wall_ts(),
            )
            assert hb_b_partial.status_code == 200 and hb_b_partial.json()["applied"] is True
            issues_partial = await check_external_reviewer_readiness(
                h.worker_repo, policy, reviewer_id=rev_b_id
            )
            assert [item["code"] for item in issues_partial] == ["osv_dependency_data_unknown"]
            # 目标 A 自身补齐组件与新鲜时间戳后，目标 A 的就绪校验才通过。
            fresh_now = datetime.now(UTC)
            hb_a_full = await h.peer.send_heartbeat(
                ready=True,
                instance_id="inst-a",
                tool_versions=tools_full,
                ruleset_updated_at=fresh_now - timedelta(minutes=1),
                component_data_updated_at={
                    "yara_offline": fresh_now - timedelta(minutes=4),
                    "osv_dependency": fresh_now - timedelta(minutes=5),
                    "pyright_typecheck": fresh_now - timedelta(minutes=2),
                },
                sampled_at=fresh_now,
                timestamp_override=_wall_ts(),
            )
            assert hb_a_full.status_code == 200 and hb_a_full.json()["applied"] is True
            assert (
                await check_external_reviewer_readiness(
                    h.worker_repo, policy, reviewer_id=h.reviewer_id
                )
                == []
            )

            # 公开内部心跳 schema 与管理员健康端点在真实实例上正常工作。
            hb_model = ReviewerHeartbeat.model_validate(
                {
                    "schema_version": "1.2",
                    "reviewer_id": rev_b_id,
                    "instance_id": "inst-b",
                    "heartbeat_id": "hb-check-1",
                    "sampled_at": datetime.now(UTC),
                    "capacity": 2,
                    "active_count": 0,
                    "queue_length": 0,
                    "tool_versions": tools_full,
                    "ready": True,
                    "ruleset_updated_at": datetime.now(UTC),
                    "component_data_updated_at": {"pyright": datetime.now(UTC)},
                }
            )
            assert hb_model.component_data_updated_at["pyright"] is not None

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["core_admin"],
                trust_env=False,
                timeout=10.0,
            ) as client:
                health = await client.get("/v1/core-admin/review-tools/health")
            assert health.status_code == 200, health.text
            health_model = ReviewOperationsResponse.model_validate(health.json())
            tools = health_model.health.tools
            assert len(tools) <= 15
            py_tools = [t for t in tools if t.name == "pyright_typecheck"]
            assert len(py_tools) == 1
            assert py_tools[0].enabled is True
            assert py_tools[0].ready is True
            assert py_tools[0].version == "1.1.410"

    asyncio.run(scenario())


def test_e2e_fail_closed_unstarted_queue_timeout_routes_manual_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(
            tmp_path,
            monkeypatch,
            capacity=3,
            max_attempts=2,
            extra_env={
                "ARTIFACT_AUTO_APPROVE_ENABLED": "true",
                "EXTERNAL_REVIEW_QUEUE_TIMEOUT_SECONDS": "1200",
                "EXTERNAL_REVIEW_EXECUTION_TIMEOUT_SECONDS": "600",
                "EXTERNAL_REVIEW_TOTAL_DEADLINE_SECONDS": "1800",
            },
        ) as h:
            policy = _policy_payload()
            policy["routing"]["degraded_action"] = "fail_closed"
            await h.activate_compatible_policy(policy_payload=policy)

            _, artifact, _ = await h.register_and_upload(
                version="v1.0.0", main_source=_MULTILINE_SAFE_SOURCE
            )
            artifact_id = artifact["id"]
            req = await h.drive_to_dispatched(artifact_id)
            req_id = req["request_id"]
            state = h.peer.get_request_state(req_id)
            assert state is not None
            qt = _queue_timeout_report(state.request, sequence=2, now=h.clock.now())
            cb = await h.peer.send_callback(
                qt,
                request_id=req_id,
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb.status_code == 200, cb.text
            assert cb.json()["applied"] is True, cb.text
            await h.run_jobs_until_idle(max_steps=40)

            db_req = await h.admin_conn.fetchrow(
                "SELECT started_at, request_state, terminal_status, terminal_reason "
                "FROM external_review_requests WHERE request_id = $1",
                req_id,
            )
            assert db_req is not None
            assert db_req["started_at"] is None
            assert db_req["request_state"] == "terminal"
            assert db_req["terminal_reason"] == "queue_timeout"
            all_reqs = await h.worker_repo.list_external_review_requests(artifact_id)
            assert len(all_reqs) == 1

            art_row = await h.worker_repo.get_artifact(artifact_id)
            assert art_row is not None
            assert art_row["review_status"] == "pending_review"

            route_runs = await _routing_runs(h, artifact_id)
            succeeded = [r for r in route_runs if r["status"] == "succeeded"]
            assert len(succeeded) == 1
            route_cov = succeeded[0]["coverage"]
            assert route_cov["route"] == "manual_review"
            assert "external_review_terminal_failed" in route_cov["reason_codes"]
            assert "policy_fail_closed" not in route_cov["reason_codes"]
            assert "deterministic_finding_reject" not in route_cov["reason_codes"]
            assert "required_stage_blocked" not in route_cov["reason_codes"]

            runs = await h.worker_repo.list_review_runs(artifact_id, include_shadow=True)
            static_runs = [r for r in runs if r["type"] == "static"]
            assert static_runs
            for run in static_runs:
                assert run["coverage"].get("scanned_file_count") in {0, None}

    asyncio.run(scenario())


def test_e2e_started_queue_timeout_failed_runtime_persists_started_at_and_auto_rejects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(
            tmp_path,
            monkeypatch,
            capacity=3,
            max_attempts=2,
            extra_env={
                "ARTIFACT_AUTO_APPROVE_ENABLED": "true",
                "EXTERNAL_REVIEW_QUEUE_TIMEOUT_SECONDS": "1200",
                "EXTERNAL_REVIEW_EXECUTION_TIMEOUT_SECONDS": "600",
                "EXTERNAL_REVIEW_TOTAL_DEADLINE_SECONDS": "1800",
            },
        ) as h:
            policy = _policy_payload()
            policy["routing"]["degraded_action"] = "fail_closed"
            await h.activate_compatible_policy(policy_payload=policy)

            _, artifact, _ = await h.register_and_upload(
                version="v1.0.0", main_source=_MULTILINE_SAFE_SOURCE
            )
            artifact_id = artifact["id"]
            req = await h.drive_to_dispatched(artifact_id)
            req_id = req["request_id"]

            # 未发送任何 in_progress 进度报告，请求记录 started_at 必须仍为 NULL。
            before = await h.admin_conn.fetchrow(
                "SELECT started_at, queued_at, last_sequence, request_state "
                "FROM external_review_requests WHERE request_id = $1",
                req_id,
            )
            assert before is not None
            assert before["started_at"] is None
            assert int(before["last_sequence"] or 0) == 0
            report_count = await h.admin_conn.fetchval(
                "SELECT count(*) FROM external_review_reports WHERE request_id = $1",
                req_id,
            )
            assert report_count is not None
            assert int(report_count) == 0

            state = h.peer.get_request_state(req_id)
            assert state is not None
            wire = state.request
            base = build_outcome_report(
                "clean_pass",
                request=wire,
                scope="full",
                sequence=2,
                now=h.clock.now(),
            )
            data = base.model_dump(mode="json")
            started_at = before["queued_at"] + timedelta(seconds=1)
            completed_at = started_at + timedelta(seconds=2)
            checks: list[dict[str, Any]] = []
            failed_runtime = False
            for original in data["checks"]:
                cid = original["id"]
                if cid == "archive_verify":
                    evidence: dict[str, Any] = {"scope": "unverified"}
                elif cid == "static_ast_graph":
                    evidence = {
                        "static": {"ruleset_version": "py-rules-v3"},
                        "import_graph": {"tool_version": "import-graph-v2"},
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
                if (
                    cid == "runtime"
                    and (original.get("target") or {}).get("role") == "fixed"
                    and not failed_runtime
                ):
                    item["status"] = "failed"
                    item["reason"] = "sandbox_timeout"
                    item["duration_ms"] = 1200
                    item["version"] = "runtime-probe-1.0"
                    item["evidence"] = {
                        "install": "failed",
                        "smoke": "skipped",
                        "network": "skipped",
                    }
                    failed_runtime = True
                checks.append(item)
            assert failed_runtime
            parsed_checks = _parse_check_results(checks)
            coverage = base.coverage
            assert coverage is not None
            data.update(
                {
                    "status": "failed",
                    "error_code": "queue_timeout",
                    "started_at": started_at.isoformat(),
                    "completed_at": completed_at.isoformat(),
                    "source_verification": {"scope": "unverified"},
                    "checks": checks,
                    "coverage": _build_coverage(coverage.required_checks, parsed_checks).model_dump(
                        mode="json"
                    ),
                    "findings": [],
                    "recommendation": "manual_review",
                    "summary": "Runtime failed after start; queue deadline also elapsed.",
                    "key_points": [],
                }
            )
            qt = ReviewReport.model_validate(data)
            assert qt.started_at is not None

            cb = await h.peer.send_callback(
                qt,
                request_id=req_id,
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb.status_code == 200, cb.text
            assert cb.json()["applied"] is True, cb.text
            await h.run_jobs_until_idle(max_steps=40)

            db_req = await h.admin_conn.fetchrow(
                "SELECT started_at, request_state, terminal_status, terminal_reason "
                "FROM external_review_requests WHERE request_id = $1",
                req_id,
            )
            assert db_req is not None
            assert db_req["started_at"] is not None
            assert db_req["started_at"].astimezone(UTC) == qt.started_at.astimezone(UTC)
            assert db_req["request_state"] == "terminal"
            assert db_req["terminal_status"] == "failed"
            assert db_req["terminal_reason"] == "queue_timeout"

            all_reqs = await h.worker_repo.list_external_review_requests(artifact_id)
            assert len(all_reqs) == 1
            assert int(all_reqs[0]["attempt"]) == 1

            runs = await h.worker_repo.list_review_runs(artifact_id, include_shadow=True)
            failed_runs = [
                r
                for r in runs
                if r["type"] == "runtime"
                and str(r.get("idempotency_key") or "").startswith(f"ext:{req_id}:")
                and (r.get("coverage") or {}).get("outcome") == "failed"
            ]
            assert failed_runs

            art_row = await h.worker_repo.get_artifact(artifact_id)
            assert art_row is not None
            assert art_row["review_status"] == "rejected"

            route_runs = await _routing_runs(h, artifact_id)
            succeeded = [r for r in route_runs if r["status"] == "succeeded"]
            assert len(succeeded) == 1
            route_cov = succeeded[0]["coverage"]
            assert route_cov["route"] == "auto_reject"
            assert "policy_fail_closed" in route_cov["reason_codes"]
            assert "external_review_terminal_failed" not in route_cov["reason_codes"]
            assert "deterministic_finding_reject" not in route_cov["reason_codes"]

    asyncio.run(scenario())


def test_e2e_pyright_config_warnings_redacted_on_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(
            tmp_path,
            monkeypatch,
            capacity=2,
            max_attempts=2,
            extra_env={"ARTIFACT_AUTO_APPROVE_ENABLED": "true"},
        ) as h:
            await h.activate_compatible_policy(policy_payload=_policy_payload())
            _, art_init, _ = await h.register_and_upload(
                version="v2.1.0", main_source=_MULTILINE_SAFE_SOURCE
            )
            artifact_id = art_init["id"]
            req = await h.drive_to_dispatched(artifact_id)
            state = h.peer.get_request_state(req["request_id"])
            assert state is not None

            main_path, main_sha = await _first_py_file(h, artifact_id)
            report = _report_with_pyright_and_osv(
                state.request,
                now=h.clock.now(),
                pyright_status="degraded",
                main_path=main_path,
                main_sha256=main_sha,
                osv_findings=[],
                osv_counts={
                    "framework_package_count": 10,
                    "plugin_package_count": 20,
                    "vulnerability_count": 0,
                    "framework_vulnerability_count": 0,
                    "plugin_vulnerability_count": 0,
                },
            )
            raw_warnings = [
                '{"api_key": "httpQuotedKey77aa88bb99"}',
                'password = "示例\'剩余内容"',
                'password = "abc\'def"',
                "'token': 'x\"httpMixedQuoteXy9z'",
                "/tmp/reviewer/work/config.json",
                "/srv/reviewer/config.yaml",
                "/workspace/plugin/pyproject.toml",
                "config:/etc/reviewer/config.yaml",
                "'token': 'httpSingleTok66cc55dd44'",
                'password = "httpPass33ee22ff11"',
                "read /etc/astrbot/http-secret.yaml and /root/.netrc",
                "scan /opt/app/main.py /var/log/astrbot/app.log /home/astrbot/.env",
                r"pyright C:\ProgramData\AstrBot\secrets.json",
                "file:///tmp/reviewer/work/config.json",
                "file:///workspace/plugin/pyproject.toml",
                r'"C:\Program Files\Reviewer\config.json"',
                '"/tmp/reviewer work/config.json"',
                r'"C:/Program Files/Reviewer/config.json"',
                "file:///tmp/reviewer,backup/config.json",
                "file:///workspace/plugin;backup/pyproject.toml",
            ]
            forbidden = (
                "httpQuotedKey77aa88bb99",
                "剩余内容",
                "bc'def",
                "httpMixedQuoteXy9z",
                "/tmp/reviewer",
                "work/config.json",
                "/srv/reviewer",
                "/workspace/plugin",
                "/etc/reviewer",
                "httpSingleTok66cc55dd44",
                "httpPass33ee22ff11",
                "http-secret.yaml",
                "/etc/",
                "/root/",
                "/opt/",
                "/var/",
                "/home/",
                "C:\\",
                "secrets.json",
                "file://",
                "Program Files",
                "reviewer work",
                "C:/",
                "reviewer,backup",
                "plugin;backup",
                "config.json",
                "pyproject.toml",
            )
            report_data = report.model_dump(mode="json")
            for check in report_data["checks"]:
                if check["id"] == "pyright_typecheck":
                    check["evidence"]["config_warnings"] = raw_warnings
                    check["reason"] = "pyright_config_fallback"
                    break
            # 可选侧照 degraded 时报告 status 仍为 completed（与契约一致）。
            report = ReviewReport.model_validate(report_data)
            cb = await h.peer.send_callback(
                report,
                request_id=req["request_id"],
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb.status_code == 200, cb.text
            assert cb.json()["applied"] is True, cb.text
            await h.run_jobs_until_idle(max_steps=40)

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["core_admin"],
                trust_env=False,
                timeout=10.0,
            ) as client:
                detail_resp = await client.get(f"/v1/artifacts/{artifact_id}")
                runs_resp = await client.get(f"/v1/artifacts/{artifact_id}/runs")

            assert detail_resp.status_code == 200, detail_resp.text
            assert runs_resp.status_code == 200, runs_resp.text
            detail_model = ArtifactDetailResponse.model_validate(detail_resp.json())
            runs_model = ReviewRunListResponse.model_validate(runs_resp.json())

            for response, runs in (
                (detail_resp, detail_model.runs),
                (runs_resp, runs_model.items),
            ):
                for bad in forbidden:
                    assert bad not in response.text, (bad, response.text)
                py_runs = [r for r in runs if r.type == "pyright_typecheck"]
                assert len(py_runs) == 1
                items = py_runs[0].coverage["config_warnings"]
                assert len(items) == len(raw_warnings)
                for item in items:
                    assert "[REDACTED]" in item
                    assert not any(bad in item for bad in forbidden)

            # 持久化在库里的运行记录本身也已脱敏。
            db_rows = await h.admin_conn.fetch(
                "SELECT coverage, raw_result FROM review_runs "
                "WHERE artifact_id = $1 AND type = 'pyright_typecheck'",
                artifact_id,
            )
            assert len(db_rows) == 1
            db_text = str(dict(db_rows[0]))
            assert "[REDACTED]" in db_text
            for bad in forbidden:
                assert bad not in db_text

    asyncio.run(scenario())


def test_e2e_worker_health_target_filter_and_optional_ocr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        rev_b_key = generate_test_keypair("rev-b-k1")
        rev_b_id = "rev-health-e2e-b"
        async with open_e2e_harness(
            tmp_path,
            monkeypatch,
            capacity=2,
            extra_env={"ARTIFACT_AUTO_APPROVE_ENABLED": "true"},
            extra_peer_public_keys={rev_b_id: {"rev-k1": rev_b_key.public_pem}},
        ) as h:
            await h.activate_compatible_policy(policy_payload=_policy_payload())
            peer_b = LocalExternalReviewPeer(
                market_public_keys=h.peer.market_public_keys,
                reviewer_keys={"rev-k1": rev_b_key},
                reviewer_id=rev_b_id,
                capacity=9,
                market_base_url=h.market.base_url,
                active_reviewer_key_id="rev-k1",
                clock=h.clock,
            )
            now_real = datetime.now(UTC)
            hb_b = await peer_b.send_heartbeat(
                ready=True,
                capacity=9,
                active_count=2,
                queue_length=4,
                instance_id="inst-b",
                ruleset_updated_at=now_real,
                sampled_at=now_real,
                timestamp_override=_wall_ts(),
            )
            assert hb_b.status_code == 200 and hb_b.json()["applied"] is True, hb_b.text

            # 目标审查端 A 离线，审查端 B 在线：workers.external_reviewer 不得借用 B。
            await h.admin_conn.execute(
                "UPDATE review_worker_heartbeats "
                "SET observed_at = now() - interval '2 hours', "
                "sampled_at = now() - interval '2 hours', "
                "expires_at = now() - interval '1 hour' "
                "WHERE worker_kind = 'external_reviewer' AND worker_id = $1",
                h.reviewer_id,
            )
            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["core_admin"],
                trust_env=False,
                timeout=10.0,
            ) as client:
                resp_offline = await client.get("/v1/core-admin/review-tools/health")
            assert resp_offline.status_code == 200, resp_offline.text
            off_model = ReviewOperationsResponse.model_validate(resp_offline.json())
            off_workers = {w.kind: w for w in off_model.health.workers}
            ext_off = off_workers["external_reviewer"]
            assert ext_off.ready is False
            assert ext_off.live_instances == 0
            assert ext_off.capacity == 0
            assert ext_off.queue_length == 0
            assert ext_off.active_count == 0
            assert resp_offline.json()["health"]["review"]["auto_approve_effective"] is False

            # A 恢复在线（心跳含初筛、不含 OCR）：可选 OCR 不拉低 auto_approve_effective。
            now_a = datetime.now(UTC)
            hb_a = await h.peer.send_heartbeat(
                ready=True,
                capacity=3,
                active_count=0,
                queue_length=1,
                instance_id="inst-a",
                ruleset_updated_at=now_a,
                sampled_at=now_a,
                timestamp_override=_wall_ts(),
            )
            assert hb_a.status_code == 200 and hb_a.json()["applied"] is True, hb_a.text
            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["core_admin"],
                trust_env=False,
                timeout=10.0,
            ) as client:
                resp_online = await client.get("/v1/core-admin/review-tools/health")
            assert resp_online.status_code == 200, resp_online.text
            on_model = ReviewOperationsResponse.model_validate(resp_online.json())
            ext_on = {w.kind: w for w in on_model.health.workers}["external_reviewer"]
            assert ext_on.ready is True
            assert ext_on.live_instances == 1
            assert ext_on.capacity == 3
            assert ext_on.queue_length == 1
            assert ext_on.active_count == 0
            assert on_model.health.review.ready is True
            assert on_model.health.review.auto_approve_effective is True
            ocr_tools = [t for t in on_model.health.tools if t.name == "ocr_deep_review"]
            assert len(ocr_tools) == 1
            assert ocr_tools[0].enabled is True
            assert ocr_tools[0].ready is False

    asyncio.run(scenario())


def test_e2e_p0_fixed_shadow_findings_persist_in_postgres_and_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.artifacts.external_review_contract import RuntimeTargetRef
    from app.artifacts.external_review_evidence import materialize_review_report
    from app.artifacts.metadata_runtime import SHADOW_STAGE
    from app.artifacts.routing_evaluator import RouteKind, RoutingEvaluator
    from app.artifacts.stages import RoutingStage, StageContext

    async def run_case(shadow_first: bool) -> None:
        async with open_e2e_harness(
            tmp_path, monkeypatch, extra_env={"ARTIFACT_AUTO_APPROVE_ENABLED": "true"}
        ) as h:
            policy_payload = _policy_payload(
                manual_review_at="medium", deterministic_reject_at="high"
            )
            await h.activate_compatible_policy(policy_payload=policy_payload)
            _plugin, art_init, _ = await h.register_and_upload(
                version="v2.0.0", main_source=_MULTILINE_SAFE_SOURCE
            )
            artifact_id = art_init["id"]
            req = await h.drive_to_dispatched(artifact_id)
            state = h.peer.get_request_state(req["request_id"])
            assert state is not None
            main_path, main_sha = await _first_py_file(h, artifact_id)

            fixed_ref = next(
                t for t in state.request.technical_context.runtime_targets if t.role != "shadow"
            )
            shadow_ref = RuntimeTargetRef(
                name=SHADOW_STAGE,
                role="shadow",
                astrbot="4.27.0",
                python=fixed_ref.python,
                image_digest="",
            )
            wire_local = state.request.model_copy(
                update={
                    "technical_context": state.request.technical_context.model_copy(
                        update={"runtime_targets": (fixed_ref, shadow_ref)}
                    )
                }
            )
            base = build_outcome_report(
                "clean_pass",
                request=wire_local,
                scope="full",
                sequence=2,
                now=h.clock.now(),
                finding_file_sha256=main_sha,
            )
            data = base.model_dump(mode="json")
            shared_rule = "RUN900_PG_FIXED_SHADOW"
            common = {
                "check_id": "runtime",
                "rule_id": shared_rule,
                "category": "dangerous_execution",
                "message": "Same base fields across fixed and shadow target.",
                "suggestion": "",
                "path": main_path,
                "line_start": 3,
                "line_end": 3,
                "file_sha256": main_sha,
                "evidence_excerpt": "",
                "deterministic": True,
                "confidence": None,
            }
            shadow_item = {
                **common,
                "severity": "critical",
                "target": shadow_ref.model_dump(mode="json"),
            }
            formal_item = {
                **common,
                "severity": "high",
                "target": fixed_ref.model_dump(mode="json"),
            }
            data["findings"] = (
                [shadow_item, formal_item] if shadow_first else [formal_item, shadow_item]
            )
            report = ReviewReport.model_validate(data)
            artifact_row = await h.worker_repo.get_artifact(artifact_id)
            assert artifact_row is not None
            db_req_row = await h.admin_conn.fetchrow(
                "SELECT * FROM external_review_requests WHERE request_id = $1",
                req["request_id"],
            )
            assert db_req_row is not None
            request_row = dict(db_req_row)
            policy_row = await h.worker_repo.get_review_policy(
                str(request_row["policy_version_id"])
            )
            assert policy_row is not None
            policy_model = parse_review_policy(
                {
                    **policy_row["policy"],
                    "metadata_runtime": {
                        "mode": "shadow",
                        "astrbot": shadow_ref.astrbot,
                        "python": shadow_ref.python,
                    },
                }
            )
            file_rows = await h.admin_conn.fetch(
                "SELECT id, path, sha256, line_count FROM artifact_files WHERE artifact_id = $1",
                artifact_id,
            )
            artifact_files = [dict(r) for r in file_rows]

            evidence = materialize_review_report(
                report=report,
                request_row=request_row,
                artifact=artifact_row,
                policy=policy_model,
                artifact_files=artifact_files,
                precheck_selection_data={
                    "astrbot": shadow_ref.astrbot,
                    "python": shadow_ref.python,
                },
            )
            assert evidence.verification_issues == []
            raw_body = report.model_dump_json().encode("utf-8")
            result = await h.worker_repo.apply_external_review_report(
                request_id=str(request_row["request_id"]),
                attempt=int(request_row["attempt"]),
                sequence=report.sequence,
                status="completed",
                raw_body=raw_body,
                body_sha256=hashlib.sha256(raw_body).hexdigest(),
                report=report.model_dump(mode="json"),
                evidence=evidence,
                now=datetime.now(UTC),
            )
            assert result is not None

            db_findings = await h.admin_conn.fetch(
                "SELECT rule_id, severity, fingerprint, run_id, deterministic "
                "FROM review_findings WHERE artifact_id = $1 AND rule_id = $2",
                artifact_id,
                shared_rule,
            )
            assert len(db_findings) == 2
            assert {r["severity"] for r in db_findings} == {"high", "critical"}
            assert len({r["fingerprint"] for r in db_findings}) == 2

            db_runs = await h.worker_repo.list_review_runs(artifact_id, include_shadow=True)
            runs_by_id = {str(r["id"]): r for r in db_runs}
            high_row = next(r for r in db_findings if r["severity"] == "high")
            crit_row = next(r for r in db_findings if r["severity"] == "critical")
            high_run = runs_by_id[str(high_row["run_id"])]
            crit_run = runs_by_id[str(crit_row["run_id"])]
            assert (high_run.get("coverage") or {}).get("target_role") != "shadow"
            assert crit_run["tool_name"] == "runtime-shadow" or (
                (crit_run.get("coverage") or {}).get("target_role") == "shadow"
            )
            assert high_row["deterministic"] is True

            evaluation = RoutingEvaluator().evaluate(
                artifact=artifact_row,
                policy=policy_model,
                runs=db_runs,
                findings=await h.worker_repo.list_findings(artifact_id),
                auto_approve_enabled=True,
            )
            assert evaluation.kind is RouteKind.AUTO_REJECT
            assert "deterministic_finding_reject" in evaluation.reason_codes

            current = await h.worker_repo.get_artifact(artifact_id)
            assert current is not None
            current_policy_row = await h.worker_repo.get_review_policy(
                str(current["policy_version_id"])
            )
            assert current_policy_row is not None
            outcome = await RoutingStage(auto_approve_enabled=True).execute(
                StageContext.create(
                    job={
                        "id": f"job-p0-e2e-{artifact_id}",
                        "artifact_id": artifact_id,
                        "type": "route_review",
                        "attempts": 1,
                        "policy_version_id": current["policy_version_id"],
                        "payload": {},
                    },
                    artifact=current,
                    policy=current_policy_row,
                    repository=h.worker_repo,
                    storage=h.worker_storage,
                    tools={},
                    logger=logging.getLogger("test.e2e.p0"),
                )
            )
            assert outcome.kind.value == "completed"
            after = await h.worker_repo.get_artifact(artifact_id)
            assert after is not None and after["review_status"] == "rejected"
            decision = await h.admin_conn.fetchrow(
                "SELECT action, to_status FROM review_decisions "
                "WHERE artifact_id = $1 ORDER BY created_at DESC LIMIT 1",
                artifact_id,
            )
            assert decision is not None and decision["action"] == "auto_reject"

    async def scenario() -> None:
        for shadow_first in (False, True):
            await run_case(shadow_first)

    asyncio.run(scenario())


def test_e2e_p2_legacy_osv_attribution_omitted_on_http_and_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = (
        "framework_package_count",
        "plugin_package_count",
        "framework_vulnerability_count",
        "plugin_vulnerability_count",
    )

    async def scenario() -> None:
        async with open_e2e_harness(
            tmp_path, monkeypatch, extra_env={"ARTIFACT_AUTO_APPROVE_ENABLED": "true"}
        ) as h:
            policy_payload = _policy_payload()
            await h.activate_compatible_policy(policy_payload=policy_payload)
            _plugin, art_init, _ = await h.register_and_upload(
                version="v2.0.0", main_source=_MULTILINE_SAFE_SOURCE
            )
            artifact_id = art_init["id"]
            req = await h.drive_to_dispatched(artifact_id)
            state = h.peer.get_request_state(req["request_id"])
            assert state is not None
            main_path, main_sha = await _first_py_file(h, artifact_id)

            report = _report_with_pyright_and_osv(
                state.request,
                now=h.clock.now(),
                pyright_status="completed",
                main_path=main_path,
                main_sha256=main_sha,
                include_pyright=False,
                osv_findings=[
                    {
                        "rule_id": "GHSA-legacy-plugin-low",
                        "severity": "low",
                        "dependency_origin": "plugin",
                    }
                ],
                osv_counts={"package_count": 42, "vulnerability_count": 1},
            )
            raw = report.model_dump(mode="json")
            for check in raw["checks"]:
                if check["id"] == "osv_dependency":
                    for key in keys:
                        check["evidence"].pop(key, None)
            legacy_report = ReviewReport.model_validate(raw)
            legacy_dump = legacy_report.model_dump(mode="json")
            for check in legacy_dump["checks"]:
                if check["id"] == "osv_dependency":
                    assert not (set(check["evidence"]) & set(keys))

            cb = await h.peer.send_callback(
                legacy_report,
                request_id=req["request_id"],
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb.status_code == 200, cb.text
            assert cb.json()["applied"] is True, cb.text
            await h.run_jobs_until_idle(max_steps=40)

            db_runs = await h.worker_repo.list_review_runs(artifact_id, include_shadow=True)
            dep_db = [r for r in db_runs if r["type"] == "dependency"]
            assert len(dep_db) == 1
            dep_row = dep_db[0]
            assert dep_row["status"] == "succeeded"
            assert dep_row["coverage"]["outcome"] == "completed"
            assert "integrity_error" not in dep_row["coverage"]
            for container in (dep_row["coverage"], dep_row["raw_result"]):
                assert not (set(container) & set(keys))
            assert dep_row["coverage"]["package_count"] == 42
            assert dep_row["coverage"]["vulnerability_count"] == 1

            sql_cov_raw = await h.admin_conn.fetchval(
                "SELECT coverage FROM review_runs WHERE id = $1", dep_row["id"]
            )
            if isinstance(sql_cov_raw, dict):
                sql_cov = sql_cov_raw
            elif isinstance(sql_cov_raw, str):
                sql_cov = json.loads(sql_cov_raw.encode("utf-8"))
            elif isinstance(sql_cov_raw, (bytes, bytearray, memoryview)):
                sql_cov = json.loads(bytes(sql_cov_raw))
            else:
                raise AssertionError("coverage payload must be a JSON object or bytes")
            assert not (set(sql_cov) & set(keys))

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["developer"],
                trust_env=False,
                timeout=10.0,
            ) as client:
                runs_resp = await client.get(f"/v1/artifacts/{artifact_id}/runs")
                detail_resp = await client.get(f"/v1/artifacts/{artifact_id}")

            assert runs_resp.status_code == 200, runs_resp.text
            assert detail_resp.status_code == 200, detail_resp.text
            for key in keys:
                assert f'"{key}"' not in runs_resp.text
            runs_model = ReviewRunListResponse.model_validate(runs_resp.json())
            dep_items = [r for r in runs_model.items if r.type == "dependency"]
            assert len(dep_items) == 1
            assert not (set(dep_items[0].coverage) & set(keys))
            assert dep_items[0].coverage["package_count"] == 42
            assert dep_items[0].coverage["vulnerability_count"] == 1
            ArtifactDetailResponse.model_validate(detail_resp.json())

    asyncio.run(scenario())


def test_e2e_unknown_advisory_check_persists_on_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(tmp_path, monkeypatch) as h:
            await h.activate_compatible_policy(policy_payload=_policy_payload())
            _, artifact, _ = await h.register_and_upload(
                version="v1.0.0", main_source=_MULTILINE_SAFE_SOURCE
            )
            artifact_id = artifact["id"]
            request = await h.drive_to_dispatched(artifact_id)
            state = h.peer.get_request_state(request["request_id"])
            assert state is not None
            _, main_sha = await _first_py_file(h, artifact_id)

            report = build_outcome_report(
                "clean_pass",
                request=state.request,
                scope="full",
                sequence=2,
                now=h.clock.now(),
                finding_file_sha256=main_sha,
            )
            data = report.model_dump(mode="json")
            data["advisory_checks"] = [
                {
                    "id": "future_check_v2",
                    "status": "completed",
                    "duration_ms": 10,
                    "version": "future-check-2.0",
                    "reason": "",
                    "evidence": {
                        "provider": "private-provider-name",
                        "prompt": "private prompt content",
                        "summary": "future check completed",
                    },
                }
            ]
            report = ReviewReport.model_validate(data)

            callback = await h.peer.send_callback(
                report,
                request_id=request["request_id"],
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert callback.status_code == 200, callback.text
            assert callback.json()["applied"] is True, callback.text
            await h.run_jobs_until_idle()

            runs = await h.worker_repo.list_review_runs(artifact_id, include_shadow=True)
            advisory_runs = [
                run
                for run in runs
                if run["type"] == "llm_summary" and run["coverage"].get("stage_name") == "advisory"
            ]
            assert len(advisory_runs) == 1
            advisory_run = advisory_runs[0]
            assert advisory_run["coverage"]["advisory_check_id"] == "future_check_v2"
            assert advisory_run["raw_result"]["evidence"]["provider"] == ("private-provider-name")
            assert advisory_run["raw_result"]["evidence"]["prompt"] == ("private prompt content")

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["developer"],
                trust_env=False,
                timeout=10.0,
            ) as client:
                response = await client.get(f"/v1/artifacts/{artifact_id}/runs")

            assert response.status_code == 200, response.text
            runs_model = ReviewRunListResponse.model_validate(response.json())
            public_run = next(
                item for item in runs_model.items if item.id == str(advisory_run["id"])
            )
            assert public_run.advisory is True
            assert public_run.label == "自动审查建议"
            assert "private-provider-name" not in response.text
            assert "private prompt content" not in response.text

    asyncio.run(scenario())
