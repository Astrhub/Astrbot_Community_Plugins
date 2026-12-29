from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from app.artifacts.diff import DIFF_TOOL_VERSION
from app.artifacts.external_review import build_external_review_request_record
from app.artifacts.external_review_contract import CheckId, ReviewReport, ReviewRequest
from app.artifacts.external_review_evidence import materialize_review_report
from app.artifacts.orchestration import ReviewOrchestrator, StageState
from app.artifacts.policy import parse_review_policy
from external_review_peer import build_outcome_report
from test_artifact_orchestration import (
    _compatible_policy_payload,
    _external_settings,
    _review_fixture,
)

pytestmark = pytest.mark.unit

CUR_SHA, CUR_TREE, CUR_SIZE = "3" * 64, "4" * 64, 1234
BASE_SHA, BASE_TREE, BASE_SIZE = "1" * 64, "2" * 64, 1000
FILE_SHA = "c" * 64
_ART_BASE = object()


def _policy_row() -> dict[str, Any]:
    policy = _compatible_policy_payload(stages=["archive_verify", "static", "diff"])
    return {"id": "pol_scope_1", "policy": policy}


def _artifact() -> dict[str, Any]:
    return {
        "id": "art_current_1",
        "plugin_id": "plugin_scope_1",
        "version": "v2.0.0",
        "normalized_version": "2.0.0",
        "archive_sha256": CUR_SHA,
        "tree_sha256": CUR_TREE,
        "size_bytes": CUR_SIZE,
        "quarantine_key": "quarantine/current.zip",
        "source_type": "upload",
        "policy_version_id": "pol_scope_1",
    }


def _base_artifact() -> dict[str, Any]:
    return {
        "id": "art_base_1",
        "plugin_id": "plugin_scope_1",
        "version": "v1.0.0",
        "normalized_version": "1.0.0",
        "archive_sha256": BASE_SHA,
        "tree_sha256": BASE_TREE,
        "size_bytes": BASE_SIZE,
        "quarantine_key": "quarantine/base.zip",
    }


def _request_row(
    base_artifact: dict[str, Any] | None = None,
    *,
    full_review_required: bool = False,
) -> dict[str, Any]:
    return build_external_review_request_record(
        artifact=_artifact(),
        plugin={"name": "astrbot_plugin_demo", "repo": "https://github.com/a/p"},
        precheck_run={"raw_result": {"metadata": {"name": "astrbot_plugin_demo"}}},
        policy_row=_policy_row(),
        base_artifact=base_artifact,
        settings=_external_settings(),
        full_review_required=full_review_required,
    )


def _materialize(row: dict[str, Any], report: ReviewReport) -> Any:
    return materialize_review_report(
        report=report,
        request_row=row,
        artifact=_artifact(),
        policy=parse_review_policy(_policy_row()["policy"]),
        artifact_files=[
            {"id": "file_main", "path": "main.py", "sha256": FILE_SHA, "line_count": 50}
        ],
        precheck_selection_data={},
    )


def _report(row: dict[str, Any], scenario: str = "clean_pass", **kwargs: Any) -> ReviewReport:
    wire = ReviewRequest.model_validate_json(bytes(row["request_body"]))
    kwargs.setdefault("sequence", 2)
    return build_outcome_report(scenario, request=wire, **kwargs)


def _edit_report(
    report: ReviewReport,
    *,
    sv: dict[str, Any] | None = None,
    ev: dict[str, Any] | None = None,
) -> ReviewReport:
    data = report.model_dump(mode="json")
    if sv is not None:
        data["source_verification"].update(sv)
    if ev is not None:
        for check in data["checks"]:
            if check["id"] == CheckId.ARCHIVE_VERIFY.value:
                check["evidence"].update(ev)
    return ReviewReport.model_validate(data)


def _archive_run(evidence: Any) -> dict[str, Any]:
    return next(r for r in evidence.runs if r["type"] == "archive_verify")


@pytest.mark.parametrize(
    "scope,has_base,full_required",
    [
        ("incremental", True, False),
        ("full", True, True),
        ("full", False, True),
        ("full", True, False),
    ],
    ids=["incremental", "forced_full_with_base", "forced_full_without_base", "fallback_full"],
)
def test_valid_incremental_and_full_reports_materialize(
    scope: str, has_base: bool, full_required: bool
) -> None:
    row = _request_row(_base_artifact() if has_base else None, full_review_required=full_required)
    report = _report(row, scope=scope)
    wire = ReviewRequest.model_validate_json(bytes(row["request_body"]))
    assert wire.technical_context.full_review_required is full_required
    if not has_base:
        assert wire.base_source is None and full_required
    assert report.source_verification is not None
    assert report.source_verification.scope == scope
    if scope == "full":
        assert report.source_verification.base_archive_sha256 is None
    else:
        assert report.source_verification.base_archive_sha256 == BASE_SHA
        assert report.source_verification.base_tree_sha256 == BASE_TREE

    evidence = _materialize(row, report)
    assert evidence.retryable_failure is False
    assert _archive_run(evidence)["coverage"]["scope"] == scope


def test_completed_report_allows_source_omitted_archive_size() -> None:
    row = _request_row(_base_artifact(), full_review_required=False)
    report = _report(row, scope="incremental")
    data = report.model_dump(mode="json")
    data["source_verification"].pop("archive_size_bytes", None)
    legacy = ReviewReport.model_validate(data)
    evidence = _materialize(row, legacy)
    assert evidence.retryable_failure is False
    assert _archive_run(evidence)["coverage"]["scope"] == "incremental"


def test_source_anomaly_reports_preserve_measured_size_on_forced_full() -> None:
    row = _request_row(_base_artifact(), full_review_required=True)
    digest_ev = _materialize(
        row, _report(row, "source_anomaly", error_code="source_digest_mismatch")
    )
    assert digest_ev.retryable_failure is False
    assert _archive_run(digest_ev)["coverage"]["scope"] == "unverified"

    measured_size = CUR_SIZE + 77
    size_ev = _materialize(
        row,
        _edit_report(
            _report(row, "source_anomaly", error_code="source_size_mismatch"),
            sv={"archive_size_bytes": measured_size},
            ev={"archive_size_bytes": measured_size},
        ),
    )
    assert size_ev.retryable_failure is False
    assert _archive_run(size_ev)["coverage"]["archive_size_bytes"] == measured_size


@pytest.mark.parametrize("has_base,full_required", [(True, False), (False, True)])
def test_transient_failure_remains_retryable(has_base: bool, full_required: bool) -> None:
    row = _request_row(_base_artifact() if has_base else None, full_review_required=full_required)
    evidence = _materialize(
        row, _report(row, "transient_service_error", error_code="reviewer_internal_error")
    )
    assert evidence.retryable_failure is True
    assert evidence.retry_reason == "reviewer_internal_error"


def test_deterministic_critical_and_degraded_evidence_on_forced_full() -> None:
    row = _request_row(_base_artifact(), full_review_required=True)
    critical = _materialize(
        row, _report(row, "deterministic_critical", finding_file_sha256=FILE_SHA)
    )
    assert critical.has_deterministic_blocker is True
    assert any(
        f["rule_id"] == "PY001" and f["deterministic"] and f["severity"] == "critical"
        for f in critical.findings
    )

    degraded_data = _report(row, scope="full").model_dump(mode="json")
    for check in degraded_data["checks"]:
        if check["id"] == CheckId.STATIC_AST_GRAPH.value:
            check["status"], check["reason"] = "degraded", "llm_unavailable"
    degraded_data.update(status="degraded", error_code="llm_unavailable", findings=[])
    degraded_data["coverage"].update(
        completed=[CheckId.ARCHIVE_VERIFY.value],
        degraded=[CheckId.STATIC_AST_GRAPH.value],
        complete=False,
    )
    degraded = _materialize(row, ReviewReport.model_validate(degraded_data))
    assert degraded.retryable_failure is False
    assert _archive_run(degraded)["coverage"]["scope"] == "full"


@pytest.mark.parametrize(
    "full_required,build",
    [
        (True, lambda r: _report(r, scope="incremental")),
        (False, lambda r: _report(r, base_archive_sha256="9" * 64)),
        (False, lambda r: _report(r, base_tree_sha256="8" * 64)),
        (
            False,
            lambda r: _edit_report(
                _report(r), sv={"base_tree_sha256": None}, ev={"base_tree_sha256": None}
            ),
        ),
        (False, lambda r: _edit_report(_report(r), ev={"base_archive_sha256": "9" * 64})),
        (False, lambda r: _edit_report(_report(r), ev={"scope": "full"})),
        (
            False,
            lambda r: _edit_report(
                _report(r),
                sv={"archive_size_bytes": CUR_SIZE + 5},
                ev={"archive_size_bytes": CUR_SIZE + 5},
            ),
        ),
        (False, lambda r: _edit_report(_report(r), ev={"archive_size_bytes": CUR_SIZE + 5})),
        (False, lambda r: _edit_report(_report(r), sv={"scope": "unverified"})),
    ],
    ids=[
        "forced_full_incremental",
        "wrong_base_archive",
        "wrong_base_tree",
        "missing_base_tree_in_both",
        "sv_ev_base_disagree",
        "scope_disagree",
        "size_wrong_in_both",
        "size_wrong_only_in_ev",
        "unverified_scope_on_completed",
    ],
)
def test_conflicting_scope_and_source_evidence_rejected(
    full_required: bool, build: Callable[[dict[str, Any]], ReviewReport]
) -> None:
    row = _request_row(_base_artifact(), full_review_required=full_required)
    with pytest.raises(ValueError, match="external_review_conflict"):
        _materialize(row, build(row))


def test_incremental_report_without_base_is_rejected() -> None:
    row = _request_row(None)
    report = _report(
        row,
        scope="incremental",
        base_archive_sha256="9" * 64,
        base_tree_sha256="8" * 64,
    )
    with pytest.raises(ValueError, match="external_review_conflict"):
        _materialize(row, report)


@pytest.mark.parametrize(
    "base_change",
    [
        "cross_plugin",
        "self_base",
        "missing_quarantine_key",
        "same_archive_digest",
        "missing_tree_digest",
        "zero_size",
    ],
)
def test_unusable_base_forces_full_review_without_base_source(base_change: str) -> None:
    base = _base_artifact()
    if base_change == "cross_plugin":
        base["plugin_id"] = "plugin_other"
    elif base_change == "self_base":
        base["id"] = _artifact()["id"]
    elif base_change == "missing_quarantine_key":
        base["quarantine_key"] = ""
    elif base_change == "same_archive_digest":
        base["archive_sha256"] = CUR_SHA
    elif base_change == "missing_tree_digest":
        base["tree_sha256"] = ""
    else:
        base["size_bytes"] = 0

    row = _request_row(base)
    wire = ReviewRequest.model_validate_json(bytes(row["request_body"]))
    assert wire.base_source is None
    assert wire.technical_context.full_review_required is True
    assert row["target_snapshot"]["full_review_required"] is True
    assert row["source_snapshot"]["base"] is None
    assert _archive_run(_materialize(row, _report(row)))["coverage"]["scope"] == "full"


async def _add_diff(
    repo: Any,
    artifact: dict[str, Any],
    *,
    full: bool,
    complete: bool = True,
    tree_sha: str | None = None,
    requested_base_id: Any = _ART_BASE,
    compared_base_id: str | None = None,
    base_tree_sha: str | None = None,
    tool_version: str = DIFF_TOOL_VERSION,
) -> dict[str, Any]:
    req_base = requested_base_id
    if req_base is _ART_BASE:
        req_base = artifact.get("base_artifact_id")
    cov = {
        "outcome": "completed",
        "stage_name": "diff",
        "complete": complete,
        "full_review_required": full,
        "current_tree_sha256": tree_sha or artifact["tree_sha256"],
        "requested_base_artifact_id": req_base,
        "compared_base_artifact_id": compared_base_id,
        "base_tree_sha256": base_tree_sha,
    }
    return await repo.create_review_run(
        {
            "artifact_id": artifact["id"],
            "type": "diff",
            "status": "succeeded",
            "tool_name": "artifact-diff",
            "tool_version": tool_version,
            "policy_version_id": artifact["policy_version_id"],
            "coverage": cov,
        }
    )


async def _base_and_current() -> tuple[Any, dict[str, Any], dict[str, Any]]:
    """Create base v0.9.0 and current v2.0.0 via public create_artifact (distinct versions)."""
    repo, seed, policy = await _review_fixture(_compatible_policy_payload(), with_diff=False)
    common = {
        "plugin_id": seed["plugin_id"],
        "source_type": "upload",
        "source_repo": seed["source_repo"],
        "submitted_by": seed["submitted_by"],
        "policy_version_id": policy["id"],
    }
    base = await repo.create_artifact(
        {
            **common,
            "version": "v0.9.0",
            "normalized_version": "0.9.0",
            "archive_sha256": BASE_SHA,
            "tree_sha256": BASE_TREE,
            "size_bytes": BASE_SIZE,
            "quarantine_key": "quarantine/base-090.zip",
        }
    )
    cur = await repo.create_artifact(
        {
            **common,
            "version": "v2.0.0",
            "normalized_version": "2.0.0",
            "archive_sha256": CUR_SHA,
            "tree_sha256": CUR_TREE,
            "size_bytes": CUR_SIZE,
            "quarantine_key": "quarantine/current-v2.zip",
            "base_artifact_id": base["id"],
        }
    )
    await repo.transition_review_status(cur["id"], "prechecking")
    await repo.transition_review_status(cur["id"], "scanning")
    await repo.create_review_run(
        {
            "artifact_id": cur["id"],
            "type": "precheck",
            "status": "succeeded",
            "tool_name": "precheck",
            "ruleset_version": "precheck-v3",
            "tool_version": "precheck-v2",
            "policy_version_id": policy["id"],
            "coverage": {"outcome": "completed", "stage_name": "precheck"},
            "raw_result": {"metadata": {"name": "astrbot_plugin_demo", "version": "v2.0.0"}},
        }
    )
    cur = await repo.get_artifact(cur["id"])
    assert cur is not None and base["version"] != cur["version"]
    assert base["plugin_id"] == cur["plugin_id"] and base["quarantine_key"]
    assert cur["base_artifact_id"] == base["id"]
    return repo, cur, base


async def _reconcile_request(repo: Any, artifact_id: str) -> dict[str, Any]:
    await ReviewOrchestrator(repo, external_review_settings=_external_settings()).reconcile(
        artifact_id
    )
    requests = await repo.list_external_review_requests(artifact_id)
    assert len(requests) == 1
    return requests[0]


def _wire(row: dict[str, Any]) -> ReviewRequest:
    return ReviewRequest.model_validate_json(bytes(row["request_body"]))


def test_orchestrator_uses_latest_valid_incremental_diff_with_real_base() -> None:
    async def run() -> dict[str, Any]:
        repo, cur, base = await _base_and_current()
        # Older full-required run for the same current tree.
        await _add_diff(
            repo,
            cur,
            full=True,
            complete=False,
            compared_base_id=base["id"],
            base_tree_sha=base["tree_sha256"],
        )
        # Latest run for the current tree is incremental and has matching base identity.
        await _add_diff(
            repo,
            cur,
            full=False,
            complete=True,
            compared_base_id=base["id"],
            base_tree_sha=base["tree_sha256"],
        )
        # Newer stale-tree diff must not be selected.
        await _add_diff(repo, cur, full=True, complete=False, tree_sha="e" * 64)
        return await _reconcile_request(repo, cur["id"])

    row = asyncio.run(run())
    assert row["target_snapshot"]["full_review_required"] is False
    wire = _wire(row)
    assert wire.technical_context.full_review_required is False
    assert wire.base_source is not None
    assert wire.base_source.archive_sha256 == BASE_SHA
    assert wire.base_source.tree_sha256 == BASE_TREE
    assert wire.base_source.archive_size_bytes == BASE_SIZE


def test_orchestrator_forwards_full_required_and_keeps_valid_base() -> None:
    async def run() -> dict[str, Any]:
        repo, cur, base = await _base_and_current()
        await _add_diff(
            repo,
            cur,
            full=True,
            complete=False,
            compared_base_id=base["id"],
            base_tree_sha=base["tree_sha256"],
        )
        await _add_diff(repo, cur, full=False, tree_sha="e" * 64)
        return await _reconcile_request(repo, cur["id"])

    wire = _wire(asyncio.run(run()))
    assert wire.technical_context.full_review_required is True
    assert wire.base_source is not None and wire.base_source.archive_sha256 == BASE_SHA


@pytest.mark.parametrize("stale_kind", ["tree", "requested_base", "tool_version"])
def test_orchestrator_ignores_unbound_diff_and_enqueues_diff(stale_kind: str) -> None:
    async def run() -> tuple[Any, list[dict[str, Any]], list[dict[str, Any]]]:
        repo, cur, base = await _base_and_current()
        kwargs: dict[str, Any] = {
            "compared_base_id": base["id"],
            "base_tree_sha": base["tree_sha256"],
        }
        if stale_kind == "tree":
            kwargs["tree_sha"] = "f" * 64
        elif stale_kind == "requested_base":
            kwargs["requested_base_id"] = "art_unrelated_base"
        else:
            kwargs["tool_version"] = "artifact-diff-v0"
        await _add_diff(repo, cur, full=False, **kwargs)
        result = await ReviewOrchestrator(
            repo, external_review_settings=_external_settings()
        ).reconcile(cur["id"])
        requests = await repo.list_external_review_requests(cur["id"])
        jobs = await repo.list_artifact_jobs(cur["id"])
        return result, requests, jobs

    result, requests, jobs = asyncio.run(run())
    assert requests == []
    assert [j["type"] for j in jobs] == ["diff_graph"]
    assert result.stage_states == {"diff": StageState.RUNNING}


@pytest.mark.parametrize("case", ["uncompared", "base_tree_drift", "compared_valid"])
def test_orchestrator_drops_uncompared_or_drifted_base(case: str) -> None:
    async def run() -> ReviewRequest:
        repo, cur, base = await _base_and_current()
        compared = case != "uncompared"
        await _add_diff(
            repo,
            cur,
            full=True,
            complete=False,
            compared_base_id=base["id"] if compared else None,
            base_tree_sha=(
                "7" * 64
                if case == "base_tree_drift"
                else (base["tree_sha256"] if compared else None)
            ),
        )
        return _wire(await _reconcile_request(repo, cur["id"]))

    wire = asyncio.run(run())
    assert wire.technical_context.full_review_required is True
    if case == "compared_valid":
        assert wire.base_source is not None
        assert wire.base_source.archive_sha256 == BASE_SHA
        assert wire.base_source.tree_sha256 == BASE_TREE
    else:
        assert wire.base_source is None
