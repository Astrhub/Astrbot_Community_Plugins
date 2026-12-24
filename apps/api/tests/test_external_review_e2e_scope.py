"""End-to-end tests for v1.2 external review scope and base evidence binding."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.artifacts.external_review_contract import CheckId, ReviewReport
from app.artifacts.models import JobType
from external_review_peer import build_outcome_report
from test_external_review_e2e_protocol import (
    HAS_PG_AND_REDIS,
    _compatible_policy_payload,
    _wall_ts,
    open_e2e_harness,
)
from test_external_review_e2e_storage_publish import (
    _complete_external_review_clean_pass,
    _manual_approve_and_publish,
)

pytestmark = pytest.mark.skipif(
    not HAS_PG_AND_REDIS,
    reason="Set ASTRBOT_TEST_DATABASE_URL and ASTRBOT_TEST_REDIS_URL to run E2E tests",
)

_TRUNCATED_V2 = "".join(f"x_{index} = {index}\n" for index in range(5100))


def _scope_policy_payload() -> dict[str, Any]:
    payload = _compatible_policy_payload()
    payload["required_stages"] = ["archive_verify", *payload["required_stages"]]
    return payload


async def _publish_v1(h: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    plugin, art, _ = await h.register_and_upload(version="v1.0.0", main_source="print('v1')\n")
    await h.admin_conn.execute(
        "UPDATE market_plugins SET repo_version = 'v1.0.0' WHERE id = $1", plugin["id"]
    )
    await _complete_external_review_clean_pass(h, art["id"])
    published = await _manual_approve_and_publish(
        h, art, reason="Publish v1 base", idempotency_key=f"approve-v1-{art['id']}"
    )
    return plugin, published


async def _send_cb(h: Any, report: ReviewReport, req: dict[str, Any], seq: int) -> Any:
    return await h.peer.send_callback(
        report,
        request_id=req["request_id"],
        attempt=req["attempt"],
        sequence=seq,
        timestamp_override=_wall_ts(),
    )


async def _route_jobs_count(h: Any, artifact_id: str) -> int:
    jobs = await h.worker_repo.list_artifact_jobs(artifact_id)
    return sum(1 for j in jobs if j["type"] == JobType.ROUTE_REVIEW.value)


def _has_external_archive_scope(runs: list[dict[str, Any]], scope: str) -> bool:
    return any(
        r["type"] == "archive_verify"
        and r.get("tool_version") == "archive-verify-1.0.0"
        and r["coverage"].get("scope") == scope
        for r in runs
    )


def test_e2e_diff_truncation_forces_full_and_rejects_incremental(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(tmp_path, monkeypatch) as h:
            await h.activate_compatible_policy(policy_payload=_scope_policy_payload())
            plugin, art_v1 = await _publish_v1(h)

            _, art_v2, _ = await h.register_and_upload(
                version="v2.0.0",
                main_source=_TRUNCATED_V2,
                existing_plugin_id=plugin["id"],
            )
            req = await h.drive_to_dispatched(art_v2["id"])
            req_id = req["request_id"]

            # Upload response predates precheck; read tree_sha256 from post-precheck DB row.
            cur_db = await h.worker_repo.get_artifact(art_v2["id"])
            assert cur_db is not None and cur_db["base_artifact_id"] == art_v1["id"]
            diff_runs = [
                r for r in await h.worker_repo.list_review_runs(art_v2["id"]) if r["type"] == "diff"
            ]
            assert len(diff_runs) == 1 and diff_runs[0]["status"] == "succeeded"
            cov = diff_runs[0]["coverage"]
            assert cov["full_review_required"] is True and cov["complete"] is False
            assert cov["reason"] == "diff_text_file_too_many_lines"
            assert cov["current_tree_sha256"] == cur_db["tree_sha256"]

            state = h.peer.get_request_state(req_id)
            assert state is not None
            wire = state.request
            assert wire.technical_context.full_review_required is True
            assert wire.base_source is not None
            assert wire.base_source.archive_sha256 == art_v1["archive_sha256"]
            assert CheckId.ARCHIVE_VERIFY in wire.technical_context.required_checks

            forged = build_outcome_report(
                "clean_pass",
                request=wire,
                sequence=2,
                scope="incremental",
                now=datetime.now(UTC),
            )
            assert forged.source_verification is not None
            assert forged.source_verification.scope == "incremental"
            assert forged.source_verification.base_archive_sha256 == (
                wire.base_source.archive_sha256
            )

            cb = await _send_cb(h, forged, req, 2)
            assert cb.status_code == 409 and cb.headers["cache-control"] == "private, no-store"
            assert cb.json()["error_code"] == "external_review_conflict"
            assert await h.worker_repo.list_external_review_reports(req_id) == []
            latest = await h.worker_repo.get_external_review_request(req_id)
            assert latest is not None and latest["request_state"] == "active"
            assert await _route_jobs_count(h, art_v2["id"]) == 0
            mid_art = await h.worker_repo.get_artifact(art_v2["id"])
            assert mid_art is not None and mid_art["review_status"] == "scanning"

            # Reconcile path returning the same signed forged report must not apply it.
            h.peer.reconcile_overrides[req_id] = forged
            await h.worker_repo.update_external_review_request(
                req_id,
                expected_state="active",
                fields={"next_reconcile_at": h.clock.now()},
            )
            h.clock.advance(60)
            before = len(h.peer.received_reconciles)
            await h.worker_runner.run_once(limit=4)
            h.peer.reconcile_overrides.pop(req_id, None)
            assert len(h.peer.received_reconciles) > before
            assert await h.worker_repo.list_external_review_reports(req_id) == []
            after_rec = await h.worker_repo.get_external_review_request(req_id)
            assert after_rec is not None and after_rec["request_state"] == "active"
            assert await _route_jobs_count(h, art_v2["id"]) == 0

            full_report = build_outcome_report(
                "clean_pass", request=wire, sequence=3, scope="full", now=datetime.now(UTC)
            )
            cb_ok = await _send_cb(h, full_report, req, 3)
            assert cb_ok.status_code == 200 and cb_ok.json()["applied"] is True, cb_ok.text
            await h.run_jobs_until_idle()
            closed = await h.worker_repo.get_external_review_request(req_id)
            assert closed is not None
            assert closed["request_state"] == "terminal"
            assert closed["terminal_status"] == "completed"
            assert await _route_jobs_count(h, art_v2["id"]) == 1
            assert len(await h.worker_repo.list_external_review_reports(req_id)) == 1
            runs = await h.worker_repo.list_review_runs(art_v2["id"], include_shadow=True)
            assert _has_external_archive_scope(runs, "full")

    asyncio.run(scenario())


def test_e2e_incremental_bound_base_and_source_anomaly_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(tmp_path, monkeypatch) as h:
            await h.activate_compatible_policy(policy_payload=_scope_policy_payload())
            plugin, art_v1 = await _publish_v1(h)

            _, art_v2, _ = await h.register_and_upload(
                version="v2.0.0",
                main_source="print('v2 small change')\n",
                existing_plugin_id=plugin["id"],
            )
            req_v2 = await h.drive_to_dispatched(art_v2["id"])
            req_v2_id = req_v2["request_id"]
            state_v2 = h.peer.get_request_state(req_v2_id)
            assert state_v2 is not None
            wire = state_v2.request
            assert wire.technical_context.full_review_required is False
            assert wire.base_source is not None
            assert wire.base_source.archive_sha256 == art_v1["archive_sha256"]
            assert wire.base_source.tree_sha256 == art_v1["tree_sha256"]

            wrong_base = build_outcome_report(
                "clean_pass",
                request=wire,
                sequence=2,
                scope="incremental",
                base_archive_sha256="9" * 64,
                base_tree_sha256="8" * 64,
                now=datetime.now(UTC),
            )
            bad_cb = await _send_cb(h, wrong_base, req_v2, 2)
            assert bad_cb.status_code == 409
            assert bad_cb.json()["error_code"] == "external_review_conflict"
            assert await h.worker_repo.list_external_review_reports(req_v2_id) == []

            good_inc = build_outcome_report(
                "clean_pass", request=wire, sequence=3, scope="incremental", now=datetime.now(UTC)
            )
            ok_cb = await _send_cb(h, good_inc, req_v2, 3)
            assert ok_cb.status_code == 200 and ok_cb.json()["applied"] is True, ok_cb.text
            await h.run_jobs_until_idle()
            closed_v2 = await h.worker_repo.get_external_review_request(req_v2_id)
            assert closed_v2 is not None and closed_v2["request_state"] == "terminal"
            runs_v2 = await h.worker_repo.list_review_runs(art_v2["id"], include_shadow=True)
            assert _has_external_archive_scope(runs_v2, "incremental")

            # Forced-full v3 (5101 lines): source anomaly keeps measured evidence size.
            _, art_v3, _ = await h.register_and_upload(
                version="v3.0.0",
                main_source=_TRUNCATED_V2 + "x_5100 = 5100\n",
                existing_plugin_id=plugin["id"],
            )
            req_v3 = await h.drive_to_dispatched(art_v3["id"])
            req_v3_id = req_v3["request_id"]
            state_v3 = h.peer.get_request_state(req_v3_id)
            assert state_v3 is not None
            assert state_v3.request.technical_context.full_review_required is True

            v3_db = await h.worker_repo.get_artifact(art_v3["id"])
            assert v3_db is not None
            measured_size = int(v3_db["size_bytes"]) + 123
            anomaly = build_outcome_report(
                "source_anomaly",
                request=state_v3.request,
                sequence=2,
                error_code="source_size_mismatch",
                now=datetime.now(UTC),
            )
            data = anomaly.model_dump(mode="json")
            data["source_verification"]["archive_size_bytes"] = measured_size
            for check in data["checks"]:
                if check["id"] == CheckId.ARCHIVE_VERIFY.value:
                    check["evidence"]["archive_size_bytes"] = measured_size
            anomaly = ReviewReport.model_validate(data)

            cb_a = await _send_cb(h, anomaly, req_v3, 2)
            assert cb_a.status_code == 200 and cb_a.json()["applied"] is True, cb_a.text
            await h.run_jobs_until_idle()
            closed_v3 = await h.worker_repo.get_external_review_request(req_v3_id)
            assert closed_v3 is not None
            assert closed_v3["terminal_reason"] == "source_size_mismatch"
            art_v3_after = await h.worker_repo.get_artifact(art_v3["id"])
            assert art_v3_after is not None
            assert art_v3_after["review_status"] == "pending_review"
            runs_v3 = await h.worker_repo.list_review_runs(art_v3["id"], include_shadow=True)
            anom_runs = [
                r
                for r in runs_v3
                if r["type"] == "archive_verify"
                and r.get("tool_version") == "archive-verify-1.0.0"
                and r.get("error_code") == "source_size_mismatch"
            ]
            assert len(anom_runs) == 1
            assert anom_runs[0]["coverage"]["archive_size_bytes"] == measured_size
            assert anom_runs[0]["coverage"]["scope"] == "unverified"

    asyncio.run(scenario())


def test_e2e_forced_full_preserves_deterministic_critical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(tmp_path, monkeypatch) as h:
            await h.activate_compatible_policy(policy_payload=_scope_policy_payload())
            plugin, art_v1 = await _publish_v1(h)

            _, art_v2, _ = await h.register_and_upload(
                version="v2.0.0",
                main_source=_TRUNCATED_V2,
                existing_plugin_id=plugin["id"],
            )
            req = await h.drive_to_dispatched(art_v2["id"])
            state = h.peer.get_request_state(req["request_id"])
            assert state is not None and state.request.technical_context.full_review_required

            main_sha = hashlib.sha256(_TRUNCATED_V2.encode("utf-8")).hexdigest()
            report = build_outcome_report(
                "deterministic_critical",
                request=state.request,
                sequence=2,
                scope="full",
                finding_file_sha256=main_sha,
                now=datetime.now(UTC),
            )
            cb = await _send_cb(h, report, req, 2)
            assert cb.status_code == 200 and cb.json()["applied"] is True, cb.text
            await h.run_jobs_until_idle()

            art_after = await h.worker_repo.get_artifact(art_v2["id"])
            assert art_after is not None and art_after["review_status"] == "rejected"
            findings = await h.worker_repo.list_findings(art_v2["id"])
            assert any(f["rule_id"] == "PY001" and f["deterministic"] for f in findings)
            v1_after = await h.worker_repo.get_artifact(art_v1["id"])
            assert v1_after is not None and v1_after["publication_status"] == "published"

    asyncio.run(scenario())
