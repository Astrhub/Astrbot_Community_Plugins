"""End-to-end acceptance tests (Group 3) for queueing, reconcile timeouts, and outcome routing."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

import httpx
import pytest

from app.artifacts.external_review_contract import CheckId
from app.artifacts.models import JobType
from external_review_peer import build_outcome_report, build_progress_report
from test_external_review_e2e_protocol import (
    PLUGIN_NAME,
    _wall_ts,
    open_e2e_harness,
)

pytestmark = pytest.mark.integration

_MULTILINE_SAFE_SOURCE = "\n".join(f"VALUE_{idx} = {idx}" for idx in range(1, 25)) + "\n"

ValueT = TypeVar("ValueT")


def _require_value(value: ValueT | None) -> ValueT:
    assert value is not None
    return value


def _auto_approve_policy_payload() -> dict[str, Any]:
    return {
        "schema_version": "1",
        "required_stages": [
            "archive_verify",
            "static",
            "diff",
            "runtime",
            "dependency",
            "triage_small_llm",
        ],
        "runtime_targets": [{"astrbot": "4.26.6", "python": "3.11"}],
        "limits": {
            "cpu": 1,
            "memory_mb": 768,
            "pids": 128,
            "timeout_seconds": 120,
        },
        "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
        "llm": {"enabled": False},
        "malware": {"clamav": False},
        "dependency": {"enabled": True},
        "ocr": {"mode": "optional", "min_skip_confidence": 0.95},
        "routing": {
            "auto_approve": True,
            "manual_review_at": "low",
            "deterministic_reject_at": "critical",
            "require_complete_coverage": True,
        },
    }


def _parse_ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


# ==============================================================================
# 验收组 3：排队、补查、超时、429 退避与 8 组审查结果路由
# ==============================================================================


def test_workers_share_dispatch_capacity_and_prune_only_finished_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(
            tmp_path,
            monkeypatch,
            extra_env={
                "EXTERNAL_REVIEW_MAX_INFLIGHT": "1",
                "EXTERNAL_REVIEW_PROGRESS_RETENTION_DAYS": "2",
            },
        ) as h:
            await h.activate_compatible_policy()
            plugin, first, _ = await h.register_and_upload(version="v1.0.0")
            _, second, _ = await h.register_and_upload(
                version="v2.0.0", existing_plugin_id=plugin["id"]
            )
            for _ in range(2):
                await h.worker_runner.run_once(limit=2)
            other = h.new_runner()
            try:
                await asyncio.gather(h.worker_runner.run_once(), other.run_once())
            finally:
                await other.close()
            assert len(h.peer.received_dispatches) == 1
            requests = [
                _require_value(await h.worker_repo.get_active_external_review_request(art["id"]))
                for art in (first, second)
            ]
            waiting, sent = sorted(requests, key=lambda row: row["phase"])
            assert waiting["phase"] == "pending_dispatch" and sent["phase"] == "queued"
            jobs = await h.worker_repo.list_artifact_jobs(waiting["artifact_id"])
            dispatch = next(j for j in jobs if j["type"] == "external_review_dispatch")
            assert dispatch["attempts"] == 0 and dispatch["status"] == "queued"
            await h.admin_conn.execute(
                "UPDATE external_review_requests SET queued_at=now()-interval '16 minutes' "
                "WHERE request_id=$1",
                waiting["request_id"],
            )
            async with httpx.AsyncClient(
                base_url=h.market.base_url, cookies=h.cookies["core_admin"], trust_env=False
            ) as client:
                response = await client.get("/v1/core-admin/review-tools/health")
                assert response.status_code == 200, response.text
                health = response.json()
            reviewer = next(
                w for w in health["health"]["workers"] if w["kind"] == "external_reviewer"
            )
            assert "external_review_queue_wait_exceeded" in reviewer["reasons"]

            rid = sent["request_id"]
            state = _require_value(h.peer.get_request_state(rid))
            for report in (
                state.latest_report,
                build_outcome_report(
                    "clean_pass", request=state.request, sequence=2, now=h.clock.now()
                ),
            ):
                response = await h.peer.send_callback(
                    report,
                    request_id=rid,
                    attempt=1,
                    sequence=report.sequence,
                    timestamp_override=_wall_ts(),
                )
                assert response.status_code == 200 and response.json()["applied"]
            await h.admin_conn.execute(
                "UPDATE external_review_reports SET received_at=now()-interval '3 days' "
                "WHERE request_id=$1",
                rid,
            )
            await h.admin_conn.execute(
                "UPDATE artifact_jobs SET available_at=now() WHERE id=$1", dispatch["id"]
            )
            restarted = h.new_runner()
            try:
                await h.run_jobs_until_idle(restarted)
            finally:
                await restarted.close()
            assert len(h.peer.received_dispatches) == 2
            reports = await h.worker_repo.list_external_review_reports(rid)
            assert [r["status"] for r in reports] == ["completed"]

    asyncio.run(scenario())


def test_reconcile_after_restart_uses_original_time_limits_and_retry_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(tmp_path, monkeypatch) as h:
            await h.activate_compatible_policy()
            _, artifact, _ = await h.register_and_upload()
            initial = await h.drive_to_dispatched(artifact["id"])
            rid = initial["request_id"]
            peer = _require_value(h.peer.get_request_state(rid))
            first = peer.request
            response = await h.peer.send_callback(
                peer.latest_report,
                request_id=rid,
                attempt=1,
                sequence=peer.latest_report.sequence,
                timestamp_override=_wall_ts(),
            )
            assert response.status_code == 200 and response.json()["applied"]
            await h.worker_repo.update_external_review_request(
                rid,
                expected_state="active",
                fields={"next_reconcile_at": h.clock.now() + timedelta(seconds=180)},
            )
            h.clock.advance(first.technical_context.time_limits.heartbeat_stale_seconds)
            h.peer.set_report(
                rid,
                build_outcome_report(
                    "transient_service_error", request=first, sequence=2, now=h.clock.now()
                ),
            )
            original = h.settings.artifacts.external_review
            changed = replace(
                original,
                max_attempts=1,
                heartbeat_stale_seconds=120,
                callback_url=f"http://127.0.0.1:8787{original.callback_path}",
            )
            h.settings = h.settings.with_updates(
                artifacts=replace(h.settings.artifacts, external_review=changed)
            )
            restarted = h.new_runner()
            try:
                await h.run_jobs_until_idle(restarted)
            finally:
                await restarted.close()
            current = _require_value(
                await h.worker_repo.get_active_external_review_request(artifact["id"])
            )
            assert current and current["attempt"] == 2
            retry_state = _require_value(h.peer.get_request_state(current["request_id"]))
            retry = retry_state.request
            assert retry.technical_context == first.technical_context
            assert retry.callback_url == first.callback_url != changed.callback_url
            assert retry.request_id != rid and retry.request_id in retry.source.download_path

    asyncio.run(scenario())


def test_e2e_single_slot_queueing_reconcile_timeouts_and_429_backoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(
            tmp_path,
            monkeypatch,
            capacity=1,
            max_attempts=2,
            extra_env={
                "EXTERNAL_REVIEW_QUEUE_TIMEOUT_SECONDS": "120",
                "EXTERNAL_REVIEW_EXECUTION_TIMEOUT_SECONDS": "60",
                "EXTERNAL_REVIEW_TOTAL_DEADLINE_SECONDS": "180",
                "EXTERNAL_REVIEW_HEARTBEAT_INTERVAL_SECONDS": "15",
                "EXTERNAL_REVIEW_HEARTBEAT_STALE_SECONDS": "30",
                "EXTERNAL_REVIEW_RECONCILE_INTERVAL_SECONDS": "10",
                "EXTERNAL_REVIEW_RECONCILE_BACKOFF_MAX_SECONDS": "20",
            },
        ) as h:
            await h.activate_compatible_policy()

            # 1. 第 1 包入槽执行（running），第 2 包先命中 429 Retry-After=17 退避再重派成功，
            #    第 2/3/4 包进入 queued（queue_position 1/2/3）。
            plugin, art1, _ = await h.register_and_upload(
                version="v1.0.0",
                main_source="print('slot-1')\n",
            )
            req1 = await h.drive_to_dispatched(art1["id"])
            req1_id = req1["request_id"]
            state1 = h.peer.get_request_state(req1_id)
            assert state1 is not None
            assert state1.phase == "running"
            assert state1.queue_position is None

            cb1 = await h.peer.send_callback(
                state1.latest_report,
                request_id=req1_id,
                attempt=1,
                sequence=state1.latest_report.sequence,
                timestamp_override=_wall_ts(),
            )
            assert cb1.status_code == 200 and cb1.json()["applied"] is True

            # 包 2 上传并注入 429 Retry-After=17。
            _, art2, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v2.0.0",
                main_source="print('slot-2')\n",
                existing_plugin_id=plugin["id"],
            )
            h.peer.next_dispatch_responses.append(("rate_limited", 17))
            # precheck -> diff_graph -> 第一次 dispatch（命中 429）
            for _ in range(3):
                await h.worker_runner.run_once(limit=1)

            assert h.peer.received_dispatches[-1]["outcome"] == "rate_limited_429"
            assert h.peer.received_dispatches[-1]["retry_after_seconds"] == 17

            req2_mid = await h.worker_repo.get_active_external_review_request(art2["id"])
            assert req2_mid is not None
            assert req2_mid["request_state"] == "active"
            assert req2_mid["phase"] == "pending_dispatch"

            art2_jobs = await h.worker_repo.list_artifact_jobs(art2["id"])
            dispatch_job2 = next(
                j for j in art2_jobs if j["type"] == JobType.EXTERNAL_REVIEW_DISPATCH.value
            )
            assert dispatch_job2["status"] == "queued"
            assert dispatch_job2["attempts"] == 1
            assert dispatch_job2["last_error_code"] == "rate_limited"
            backoff_delta = (
                _parse_ts(dispatch_job2["available_at"]) - _parse_ts(dispatch_job2["updated_at"])
            ).total_seconds()
            assert backoff_delta >= 16.0

            # 模拟等待退避到期后重派成功（不实际 sleep）。
            await h.admin_conn.execute(
                "UPDATE artifact_jobs SET available_at = now() - interval '1 second' WHERE id = $1",
                dispatch_job2["id"],
            )
            await h.worker_runner.run_once(limit=1)
            assert h.peer.received_dispatches[-1]["outcome"] == "accepted_202"

            req2 = await h.worker_repo.get_active_external_review_request(art2["id"])
            assert req2 is not None and req2["phase"] == "queued"
            req2_id = req2["request_id"]
            state2 = h.peer.get_request_state(req2_id)
            assert state2 is not None
            assert state2.phase == "queued"
            assert state2.queue_position == 1
            cb2 = await h.peer.send_callback(
                state2.latest_report,
                request_id=req2_id,
                attempt=1,
                sequence=state2.latest_report.sequence,
                timestamp_override=_wall_ts(),
            )
            assert cb2.status_code == 200 and cb2.json()["applied"] is True

            # 提交并派发包 3、包 4。
            _, art3, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v3.0.0",
                main_source="print('slot-3')\n",
                existing_plugin_id=plugin["id"],
            )
            req3 = await h.drive_to_dispatched(art3["id"])
            req3_id = req3["request_id"]
            state3 = h.peer.get_request_state(req3_id)
            assert state3 is not None and state3.queue_position == 2
            cb3 = await h.peer.send_callback(
                state3.latest_report,
                request_id=req3_id,
                attempt=1,
                sequence=state3.latest_report.sequence,
                timestamp_override=_wall_ts(),
            )
            assert cb3.status_code == 200 and cb3.json()["applied"] is True

            _, art4, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v4.0.0",
                main_source="print('slot-4')\n",
                existing_plugin_id=plugin["id"],
            )
            req4 = await h.drive_to_dispatched(art4["id"])
            req4_id = req4["request_id"]
            state4 = h.peer.get_request_state(req4_id)
            assert state4 is not None and state4.queue_position == 3
            cb4 = await h.peer.send_callback(
                state4.latest_report,
                request_id=req4_id,
                attempt=1,
                sequence=state4.latest_report.sequence,
                timestamp_override=_wall_ts(),
            )
            assert cb4.status_code == 200 and cb4.json()["applied"] is True

            # 核对 4 包状态与排队/执行分计字段。
            db_req1 = await h.worker_repo.get_external_review_request(req1_id)
            assert db_req1 is not None
            assert db_req1["phase"] == "running"
            assert db_req1["target_snapshot"].get("queue_position") is None
            assert db_req1["started_at"] is not None
            assert db_req1["execution_deadline_at"] is not None
            assert (
                _parse_ts(db_req1["execution_deadline_at"]) - _parse_ts(db_req1["started_at"])
            ) == timedelta(seconds=60)

            for req_id, expected_pos in ((req2_id, 1), (req3_id, 2), (req4_id, 3)):
                db_q = await h.worker_repo.get_external_review_request(req_id)
                assert db_q is not None
                assert db_q["phase"] == "queued"
                assert db_q["target_snapshot"].get("queue_position") == expected_pos
                assert db_q["started_at"] is None
                assert db_q["execution_deadline_at"] is None

            # 2. 包 1 心跳失联后先走 reconcile 补查，预设终态报告成功复用回调事务完成路由而非误判超时。
            #    在等待包 2 验证 queue_timeout 期间，覆写包 2 的 reconcile 响应用以保持排队状态。
            seq_counters = {req2_id: 20, req3_id: 20, req4_id: 20}

            def _next_seq(rid: str) -> int:
                seq_counters[rid] += 1
                return seq_counters[rid]

            h.peer.reconcile_overrides[req2_id] = lambda rid: build_progress_report(
                request=state2.request,
                sequence=_next_seq(rid),
                phase="queued",
                queue_position=1,
                queued_at=state2.queued_at,
                last_heartbeat_at=h.clock.now(),
                now=h.clock.now(),
            )
            h.peer.reconcile_overrides[req3_id] = lambda rid: build_progress_report(
                request=state3.request,
                sequence=_next_seq(rid),
                phase="queued",
                queue_position=2,
                queued_at=state3.queued_at,
                last_heartbeat_at=h.clock.now(),
                now=h.clock.now(),
            )
            h.peer.reconcile_overrides[req4_id] = lambda rid: build_progress_report(
                request=state4.request,
                sequence=_next_seq(rid),
                phase="queued",
                queue_position=3,
                queued_at=state4.queued_at,
                last_heartbeat_at=h.clock.now(),
                now=h.clock.now(),
            )

            h.clock.advance(35)  # 超过 heartbeat_stale_seconds=30，仍小于 execution_timeout=60
            h.peer.set_report(
                req1_id,
                build_outcome_report(
                    "clean_pass",
                    request=state1.request,
                    sequence=2,
                    now=h.clock.now(),
                ),
            )
            reconciles_before = len(h.peer.received_reconciles)
            await h.run_jobs_until_idle()

            assert any(
                item["request_id"] == req1_id and item["outcome"] == "report_200"
                for item in h.peer.received_reconciles[reconciles_before:]
            )
            db_req1_done = await h.worker_repo.get_external_review_request(req1_id)
            assert db_req1_done is not None
            assert db_req1_done["request_state"] == "terminal"
            assert db_req1_done["phase"] == "completed"
            assert db_req1_done["terminal_status"] == "completed"
            art1_done = await h.worker_repo.get_artifact(art1["id"])
            assert art1_done is not None and art1_done["review_status"] == "pending_review"

            # 3. 推进时钟超过 execution_timeout_seconds=60（总计 70s < queue_timeout=120），
            #    验证排队中的包 2/3/4 不会消耗执行预算也不会触发 execution_timeout。
            h.clock.advance(35)  # T0 + 70s
            await h.run_jobs_until_idle()
            for req_id, art_id in (
                (req2_id, art2["id"]),
                (req3_id, art3["id"]),
                (req4_id, art4["id"]),
            ):
                row = await h.worker_repo.get_external_review_request(req_id)
                assert row is not None
                assert row["request_state"] == "active"
                assert row["phase"] == "queued"
                assert row["started_at"] is None
                assert row["execution_deadline_at"] is None
                art_row = await h.worker_repo.get_artifact(art_id)
                assert art_row is not None and art_row["review_status"] == "scanning"

            # 4. 让包 3（T0 + 75s）和包 4（T0 + 115s）先后进入 running，包 2 维持 queued。
            h.clock.advance(5)  # T0 + 75s
            req3_started_at = h.clock.now()
            cb3_run = await h.peer.send_callback(
                build_progress_report(
                    request=state3.request,
                    sequence=_next_seq(req3_id),
                    phase="running",
                    queued_at=state3.queued_at,
                    started_at=req3_started_at,
                    last_heartbeat_at=req3_started_at,
                    now=req3_started_at,
                ),
                request_id=req3_id,
                attempt=1,
                sequence=seq_counters[req3_id],
                timestamp_override=_wall_ts(),
            )
            assert cb3_run.status_code == 200 and cb3_run.json()["applied"] is True
            h.peer.reconcile_overrides[req3_id] = lambda rid: build_progress_report(
                request=state3.request,
                sequence=_next_seq(rid),
                phase="running",
                queued_at=state3.queued_at,
                started_at=req3_started_at,
                last_heartbeat_at=h.clock.now(),
                now=h.clock.now(),
            )

            h.clock.advance(40)  # T0 + 115s
            req4_started_at = h.clock.now()
            cb4_run = await h.peer.send_callback(
                build_progress_report(
                    request=state4.request,
                    sequence=_next_seq(req4_id),
                    phase="running",
                    queued_at=state4.queued_at,
                    started_at=req4_started_at,
                    last_heartbeat_at=req4_started_at,
                    now=req4_started_at,
                ),
                request_id=req4_id,
                attempt=1,
                sequence=seq_counters[req4_id],
                timestamp_override=_wall_ts(),
            )
            assert cb4_run.status_code == 200 and cb4_run.json()["applied"] is True
            h.peer.reconcile_overrides[req4_id] = lambda rid: build_progress_report(
                request=state4.request,
                sequence=_next_seq(rid),
                phase="running",
                queued_at=state4.queued_at,
                started_at=req4_started_at,
                last_heartbeat_at=req4_started_at,
                now=h.clock.now(),
            )

            # 5a. queue_timeout：T0 + 125s 超过包 2 queue_deadline_at（T0 + 120s）。
            h.clock.advance(10)  # T0 + 125s
            await h.run_jobs_until_idle()
            db_req2_timeout = await h.worker_repo.get_external_review_request(req2_id)
            assert db_req2_timeout is not None
            assert db_req2_timeout["request_state"] == "terminal"
            assert db_req2_timeout["phase"] == "queue_timeout"
            assert db_req2_timeout["terminal_status"] == "queue_timeout"
            art2_timeout = await h.worker_repo.get_artifact(art2["id"])
            assert art2_timeout is not None and art2_timeout["review_status"] == "pending_review"

            # 5b. execution_timeout：T0 + 140s 超过包 3 execution_deadline_at（T0 + 135s）。
            h.clock.advance(15)  # T0 + 140s
            await h.run_jobs_until_idle()
            db_req3_timeout = await h.worker_repo.get_external_review_request(req3_id)
            assert db_req3_timeout is not None
            assert db_req3_timeout["request_state"] == "terminal"
            assert db_req3_timeout["phase"] == "execution_timeout"
            assert db_req3_timeout["terminal_status"] == "execution_timeout"
            art3_timeout = await h.worker_repo.get_artifact(art3["id"])
            assert art3_timeout is not None and art3_timeout["review_status"] == "pending_review"

            # 5c. external_review_timeout：包 4 处于 running（execution_deadline_at = T0 + 175s），
            #     心跳失联（last_heartbeat_at = T0 + 115s）且对端持续返回 503 达到退避上限（20s）。
            h.peer.reconcile_overrides[req4_id] = 503
            h.clock.advance(6)  # T0 + 146s (stale: 31s > 30s) -> backoff 10s
            await h.worker_runner.run_once(limit=1)
            mid_req4 = await h.worker_repo.get_external_review_request(req4_id)
            assert mid_req4 is not None
            assert mid_req4["request_state"] == "active"
            assert mid_req4["reconcile_backoff_seconds"] == 10

            h.clock.advance(10)  # T0 + 156s -> backoff 20s == backoff_max
            await h.worker_runner.run_once(limit=1)
            mid_req4_b2 = await h.worker_repo.get_external_review_request(req4_id)
            assert mid_req4_b2 is not None
            assert mid_req4_b2["request_state"] == "active"
            assert mid_req4_b2["reconcile_backoff_seconds"] == 20

            h.clock.advance(10)  # T0 + 166s (< 175s)，仍因心跳失联触发补查并达到退避上限关单
            await h.run_jobs_until_idle()
            db_req4_timeout = await h.worker_repo.get_external_review_request(req4_id)
            assert db_req4_timeout is not None
            assert db_req4_timeout["request_state"] == "terminal"
            assert db_req4_timeout["phase"] == "external_review_timeout"
            assert db_req4_timeout["terminal_status"] == "external_review_timeout"
            art4_timeout = await h.worker_repo.get_artifact(art4["id"])
            assert art4_timeout is not None and art4_timeout["review_status"] == "pending_review"

    asyncio.run(scenario())


def test_e2e_queue_timeout_after_reviewer_loses_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(tmp_path, monkeypatch) as h:
            await h.activate_compatible_policy(policy_payload=_auto_approve_policy_payload())
            _, artifact, _ = await h.register_and_upload(version="v7.0.0")
            request = await h.drive_to_dispatched(artifact["id"])
            request_id = request["request_id"]
            h.peer.reconcile_overrides[request_id] = 404
            deadline = _parse_ts(request["queue_deadline_at"])
            h.clock.advance((deadline - h.clock.now()).total_seconds() + 1)
            await h.run_jobs_until_idle()

            updated = await h.worker_repo.get_artifact(artifact["id"])
            assert updated is not None and updated["review_status"] == "pending_review"
            closed = await h.worker_repo.get_external_review_request(request_id)
            assert closed is not None and closed["request_state"] == "terminal"
            assert closed["terminal_status"] == "queue_timeout"

    asyncio.run(scenario())


def test_e2e_review_outcome_vectors_and_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(
            tmp_path,
            monkeypatch,
            capacity=2,
            max_attempts=2,
            extra_env={
                "EXTERNAL_REVIEW_QUEUE_TIMEOUT_SECONDS": "120",
                "EXTERNAL_REVIEW_EXECUTION_TIMEOUT_SECONDS": "60",
                "EXTERNAL_REVIEW_TOTAL_DEADLINE_SECONDS": "180",
            },
        ) as h:
            await h.activate_compatible_policy(policy_payload=_auto_approve_policy_payload())

            async def submit_and_callback(
                *,
                version: str,
                scenario_name: str,
                plugin_id: str | None = None,
                error_code: str | None = None,
            ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
                plg, art, _ = await h.register_and_upload(
                    plugin_name=PLUGIN_NAME,
                    version=version,
                    main_source=_MULTILINE_SAFE_SOURCE,
                    existing_plugin_id=plugin_id,
                )
                req = await h.drive_to_dispatched(art["id"])
                req_id = req["request_id"]
                peer_state = h.peer.get_request_state(req_id)
                assert peer_state is not None
                report = build_outcome_report(
                    scenario_name,
                    request=peer_state.request,
                    sequence=2,
                    error_code=error_code,
                    finding_file_sha256=hashlib.sha256(_MULTILINE_SAFE_SOURCE.encode()).hexdigest(),
                    now=h.clock.now(),
                )
                if scenario_name == "py006_confirmed":
                    assert report.findings
                    original = report.findings[0]
                    unrelated = original.model_copy(
                        update={
                            "message": "response_body_to_exec",
                            "evidence_excerpt": "flow_confirmed=true",
                        }
                    )
                    model = original.model_copy(
                        update={
                            "check_id": CheckId.TRIAGE_SMALL_LLM,
                            "message": "model suggestion",
                            "deterministic": False,
                            "confidence": 0.9,
                        }
                    )
                    report = report.model_copy(update={"findings": (original, unrelated, model)})
                cb = await h.peer.send_callback(
                    report,
                    request_id=req_id,
                    attempt=1,
                    sequence=2,
                    timestamp_override=_wall_ts(),
                )
                assert cb.status_code == 200, cb.text
                assert cb.json()["applied"] is True
                await h.run_jobs_until_idle()
                updated_art = await h.worker_repo.get_artifact(art["id"])
                assert updated_art is not None
                return plg, updated_art, req

            # 1a. 正常通过：clean_pass (v1.0.0) -> approved + published，并绑定 repo_version 成为稳定版。
            plugin, art_v10_init, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v1.0.0",
                main_source=_MULTILINE_SAFE_SOURCE,
            )
            await h.admin_conn.execute(
                "UPDATE market_plugins SET repo_version = 'v1.0.0' WHERE id = $1",
                plugin["id"],
            )
            req_v10 = await h.drive_to_dispatched(art_v10_init["id"])
            state_v10 = h.peer.get_request_state(req_v10["request_id"])
            assert state_v10 is not None
            cb_v10 = await h.peer.send_callback(
                build_outcome_report(
                    "clean_pass",
                    request=state_v10.request,
                    sequence=2,
                    now=h.clock.now(),
                ),
                request_id=req_v10["request_id"],
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb_v10.status_code == 200 and cb_v10.json()["applied"] is True
            await h.run_jobs_until_idle()
            art_v10 = await h.worker_repo.get_artifact(art_v10_init["id"])
            assert art_v10 is not None
            assert art_v10["review_status"] == "approved"
            assert art_v10["publication_status"] == "published"
            plugin_v10 = await h.worker_store.get_plugin(plugin["id"])
            assert plugin_v10 is not None
            assert plugin_v10["status"] == "listed"
            assert plugin_v10["current_artifact_id"] == art_v10["id"]

            # 1b. 可选 OCR 合法跳过且高置信：ocr_optional_skip_valid (v1.1.0) -> approved。
            _, art_v11, _ = await submit_and_callback(
                version="v1.1.0",
                scenario_name="ocr_optional_skip_valid",
                plugin_id=plugin["id"],
            )
            assert art_v11["review_status"] == "approved"
            assert art_v11["publication_status"] == "published"

            # 2a. 确定性高危：deterministic_critical (v2.0.0) -> auto_reject，稳定版不受影响。
            _, art_v20, _ = await submit_and_callback(
                version="v2.0.0",
                scenario_name="deterministic_critical",
                plugin_id=plugin["id"],
            )
            assert art_v20["review_status"] == "rejected"
            dec_v20 = await h.worker_repo.list_review_decisions(art_v20["id"])
            assert any(item["action"] == "auto_reject" for item in dec_v20)
            plugin_after_reject = await h.worker_store.get_plugin(plugin["id"])
            assert plugin_after_reject is not None
            assert plugin_after_reject["status"] == "listed"
            assert plugin_after_reject["current_artifact_id"] == art_v10["id"]

            # 2b. PY006 确认数据流：py006_confirmed (v2.1.0) -> critical, deterministic=True -> rejected。
            _, art_v21, _ = await submit_and_callback(
                version="v2.1.0",
                scenario_name="py006_confirmed",
                plugin_id=plugin["id"],
            )
            assert art_v21["review_status"] == "rejected"
            findings_v21 = await h.worker_repo.list_findings(art_v21["id"])
            py006_v21 = [f for f in findings_v21 if f["rule_id"] == "PY006" and f["deterministic"]]
            assert len(py006_v21) == 1
            assert py006_v21[0]["severity"] == "critical"
            assert py006_v21[0]["deterministic"] is True

            # 同一报告的其他静态发现和模型发现不能借用已确认的数据流。
            others = [f for f in findings_v21 if f["rule_id"] == "PY006" and not f["deterministic"]]
            assert {f["source"] for f in others} == {"static", "llm"}
            assert all(f["severity"] == "medium" for f in others)
            # 2c. PY006 未确认共现：py006_cooccurrence (v2.2.0) -> medium, deterministic=False -> pending_review。
            _, art_v22, _ = await submit_and_callback(
                version="v2.2.0",
                scenario_name="py006_cooccurrence",
                plugin_id=plugin["id"],
            )
            assert art_v22["review_status"] == "pending_review"
            findings_v22 = await h.worker_repo.list_findings(art_v22["id"])
            py006_v22 = [f for f in findings_v22 if f["rule_id"] == "PY006"]
            assert len(py006_v22) == 1
            assert py006_v22[0]["severity"] == "medium"
            assert py006_v22[0]["deterministic"] is False

            # 3. 当前包异常：source_anomaly -> pending_review，绝不自动重派。
            _, art_v30, _ = await submit_and_callback(
                version="v3.0.0",
                scenario_name="source_anomaly",
                plugin_id=plugin["id"],
                error_code="source_digest_mismatch",
            )
            assert art_v30["review_status"] == "pending_review"
            reqs_v30 = await h.worker_repo.list_external_review_requests(art_v30["id"])
            assert len(reqs_v30) == 1
            assert reqs_v30[0]["attempt"] == 1
            assert reqs_v30[0]["request_state"] == "terminal"
            assert reqs_v30[0]["terminal_reason"] == "source_digest_mismatch"

            # 4. 运行时或依赖不完整：runtime_or_dep_incomplete -> pending_review。
            _, art_v40, _ = await submit_and_callback(
                version="v4.0.0",
                scenario_name="runtime_or_dep_incomplete",
                plugin_id=plugin["id"],
            )
            assert art_v40["review_status"] == "pending_review"

            # 5a. OCR 部分完成：ocr_partial (ocr_budget_exhausted) -> pending_review。
            _, art_v50, _ = await submit_and_callback(
                version="v5.0.0",
                scenario_name="ocr_partial",
                plugin_id=plugin["id"],
                error_code="ocr_budget_exhausted",
            )
            assert art_v50["review_status"] == "pending_review"

            # 5b. OCR 非法跳过：ocr_optional_skip_unauthorized -> pending_review。
            _, art_v51, _ = await submit_and_callback(
                version="v5.1.0",
                scenario_name="ocr_optional_skip_unauthorized",
                plugin_id=plugin["id"],
            )
            assert art_v51["review_status"] == "pending_review"

            # 6a. 模型不可用对照：llm_unavailable -> pending_review。
            _, art_v60, _ = await submit_and_callback(
                version="v6.0.0",
                scenario_name="llm_unavailable",
                plugin_id=plugin["id"],
            )
            assert art_v60["review_status"] == "pending_review"

            # 6b. 模型不可用 + 确定性阻断：llm_unavailable_with_critical -> rejected。
            _, art_v61, _ = await submit_and_callback(
                version="v6.1.0",
                scenario_name="llm_unavailable_with_critical",
                plugin_id=plugin["id"],
            )
            assert art_v61["review_status"] == "rejected"

            # 暂时性服务故障只在原始期限和重试预算内重新派发。
            _, art_v80_init, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v8.0.0",
                main_source=_MULTILINE_SAFE_SOURCE,
                existing_plugin_id=plugin["id"],
            )
            req_v80_1 = await h.drive_to_dispatched(art_v80_init["id"])
            req1_id_v80 = req_v80_1["request_id"]
            orig_deadline_at = _parse_ts(req_v80_1["deadline_at"])
            state_v80_1 = h.peer.get_request_state(req1_id_v80)
            assert state_v80_1 is not None

            cb_v80_1 = await h.peer.send_callback(
                build_outcome_report(
                    "transient_service_error",
                    request=state_v80_1.request,
                    sequence=2,
                    error_code="reviewer_internal_error",
                    now=h.clock.now(),
                ),
                request_id=req1_id_v80,
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb_v80_1.status_code == 200 and cb_v80_1.json()["applied"] is True

            reqs_after_1 = sorted(
                await h.worker_repo.list_external_review_requests(art_v80_init["id"]),
                key=lambda item: item["attempt"],
            )
            assert len(reqs_after_1) == 2
            assert reqs_after_1[0]["attempt"] == 1
            assert reqs_after_1[0]["request_state"] == "superseded"
            assert reqs_after_1[1]["attempt"] == 2
            assert reqs_after_1[1]["request_state"] == "active"
            assert reqs_after_1[0]["superseded_by_request_id"] == reqs_after_1[1]["request_id"]
            # 严格核对 attempt=2 继承 attempt=1 的原 deadline_at。
            assert _parse_ts(reqs_after_1[1]["deadline_at"]) == orig_deadline_at
            assert h.clock.now() < _parse_ts(reqs_after_1[1]["queue_deadline_at"])

            # 派发 attempt=2 并再次返回 transient_service_error（达 max_attempts=2）。
            req_v80_2 = await h.drive_to_dispatched(art_v80_init["id"])
            assert req_v80_2["request_id"] == reqs_after_1[1]["request_id"]
            assert req_v80_2["attempt"] == 2
            state_v80_2 = h.peer.get_request_state(req_v80_2["request_id"])
            assert state_v80_2 is not None
            api_ext = h.market.app.state.settings.artifacts.external_review
            assert not api_ext.callback_url and not api_ext.signing_private_key
            assert api_ext.max_attempts == 1
            first = state_v80_1.request
            retry = state_v80_2.request
            assert retry.technical_context == first.technical_context
            assert retry.callback_url == first.callback_url
            assert retry.metadata == first.metadata
            source = retry.source
            assert source is not None
            assert retry.request_id in source.download_path
            if first.base_source:
                base_source = retry.base_source
                assert base_source is not None
                assert retry.request_id in base_source.download_path

            cb_v80_2 = await h.peer.send_callback(
                build_outcome_report(
                    "transient_service_error",
                    request=state_v80_2.request,
                    sequence=2,
                    error_code="reviewer_internal_error",
                    now=h.clock.now(),
                ),
                request_id=req_v80_2["request_id"],
                attempt=2,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb_v80_2.status_code == 200 and cb_v80_2.json()["applied"] is True
            await h.run_jobs_until_idle()

            reqs_after_2 = sorted(
                await h.worker_repo.list_external_review_requests(art_v80_init["id"]),
                key=lambda item: item["attempt"],
            )
            assert len(reqs_after_2) == 2  # 不再生成 attempt=3
            assert reqs_after_2[1]["request_state"] == "terminal"
            assert reqs_after_2[1]["terminal_status"] == "failed"
            assert reqs_after_2[1]["terminal_reason"] == "reviewer_internal_error"

            art_v80_final = await h.worker_repo.get_artifact(art_v80_init["id"])
            assert art_v80_final is not None and art_v80_final["review_status"] == "pending_review"

    asyncio.run(scenario())
