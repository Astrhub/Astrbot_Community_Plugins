from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TypedDict

import pytest
from fastapi.testclient import TestClient

from app.artifacts.diff import DIFF_TOOL_VERSION
from app.artifacts.orchestration import ReviewOrchestrator
from app.artifacts.policy import review_policy_sha256
from app.artifacts.policy_service import ReviewPolicyService
from app.artifacts.repository import PgArtifactRepository
from app.artifacts.schemas import ArtifactDetailResponse
from app.artifacts.models import JobStatus, ReviewStatus
from app.artifacts.service import public_artifact
from app.config import load_settings
from app.main import create_app
from test_artifact_orchestration import _external_settings
from test_artifact_repository import artifact_payload, make_repository


class _ReviewArgs(TypedDict):
    actor: dict[str, str]
    reason: str
    archive_sha256: str
    confirmed: bool


class _ReviewActionArgs(_ReviewArgs):
    action: str


class _ReviewCommand(_ReviewActionArgs):
    idempotency_key: str


def _compatible_policy_doc() -> dict:
    return {
        "schema_version": "1",
        "required_stages": ["static", "diff", "archive_verify"],
        "runtime_targets": [],
        "limits": {
            "cpu": 1,
            "memory_mb": 768,
            "pids": 128,
            "timeout_seconds": 120,
        },
        "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
        "llm": {"enabled": False},
        "malware": {"clamav": False},
        "dependency": {"enabled": False},
        "routing": {"auto_approve": False, "manual_review_at": "low"},
    }


def _retired_policy_doc() -> dict:
    return {
        **_compatible_policy_doc(),
        "required_stages": ["static", "clamav"],
        "malware": {"clamav": True},
    }


async def _bind_policy(repo, artifact_id: str, policy_doc: dict | None = None) -> dict:
    for existing in repo.policies.values():
        if existing.get("status") == "active" and existing.get("is_default"):
            existing["status"] = "retired"
    doc = policy_doc or _compatible_policy_doc()
    policy = await repo.create_review_policy(
        {
            "version": f"manual-policy-{len(repo.policies) + 1}",
            "schema_version": "1",
            "status": "active",
            "is_default": True,
            "policy": doc,
            "policy_sha256": review_policy_sha256(doc),
            "validation_summary": {"valid": True},
        }
    )
    repo.artifacts[artifact_id]["policy_version_id"] = policy["id"]
    return policy


@pytest.mark.parametrize("state", ["scanning", "pending_review", "processing_failed"])
@pytest.mark.unit
def test_manual_approve_closes_external_request_and_is_atomic_and_idempotent(state):
    async def scenario():
        repo, owner, plugin = make_repository()
        artifact = await repo.create_artifact(
            {**artifact_payload(plugin, owner), "tree_sha256": "b" * 64}
        )
        aid = artifact["id"]
        policy = await _bind_policy(repo, aid)
        repo.artifacts[aid]["review_status"] = state
        run = await repo.create_review_run(
            {
                "artifact_id": aid,
                "type": "archive_verify",
                "status": "failed",
                "error_code": "external_review_timeout",
            }
        )
        job = await repo.enqueue_job(
            {
                "artifact_id": aid,
                "type": "diff_graph",
                "stage_name": "diff",
                "idempotency_key": "scan-old",
            }
        )
        req = await repo.create_external_review_request(
            {
                "request_id": f"xrv_manual_{state}",
                "artifact_id": aid,
                "attempt": 1,
                "reviewer_id": "reviewer-lab-1",
                "policy_version_id": policy["id"],
                "source_snapshot": {"archive_sha256": artifact["archive_sha256"]},
                "target_snapshot": {},
                "request_body": b"{}",
                "request_sha256": "c" * 64,
                "queue_deadline_at": datetime.now(UTC) + timedelta(minutes=30),
                "deadline_at": datetime.now(UTC) + timedelta(minutes=35),
            }
        )
        args = _ReviewCommand(
            action="manual_approve",
            actor={"id": "admin-1", "role": "admin"},
            reason="已人工核对提交包",
            archive_sha256=artifact["archive_sha256"],
            confirmed=True,
            idempotency_key="manual-1",
        )
        approved, repeated = await asyncio.gather(
            repo.review_action(aid, **args), repo.review_action(aid, **args)
        )
        assert approved is not None
        assert repeated is not None
        assert approved["review_status"] == repeated["review_status"] == "approved"
        assert repo.jobs[job["id"]]["status"] == "cancelled"
        closed_req = await repo.get_external_review_request(req["request_id"])
        assert closed_req is not None
        assert closed_req["request_state"] == "terminal"
        assert closed_req["phase"] == "cancelled"
        assert closed_req["terminal_status"] == "manual_decided"
        assert closed_req["terminal_reason"] == "manual_approve"
        assert len([j for j in repo.jobs.values() if j["type"] == "publish"]) == 1
        assert len(repo.decisions) == 1
        assert len(repo.outbox) == 1
        event = next(iter(repo.outbox.values()))
        assert event["event_type"] == "artifact_approved"
        assert event["recipient_user_id"] == owner["id"]
        assert event["payload"]["reason"] == args["reason"]
        assert event["payload"]["decision_id"] in repo.decisions
        assert repo.runs[run["id"]]["status"] == "failed"
        decision = next(iter(repo.decisions.values()))
        assert decision["metadata"]["scan_snapshot"][0]["error_code"] == "external_review_timeout"
        await repo.update_artifact_review_coverage(aid, {"incorrect_late_result": True})
        assert "incorrect_late_result" not in repo.artifacts[aid]["review_coverage"]
        with pytest.raises(ValueError, match="review_already_approved"):
            await repo.enqueue_job(
                {
                    "artifact_id": aid,
                    "type": "diff_graph",
                    "stage_name": "diff",
                    "idempotency_key": "late-scan",
                }
            )
        conflicting_args = args.copy()
        conflicting_args["reason"] = "different"
        with pytest.raises(ValueError, match="idempotency_key_conflict"):
            await repo.review_action(aid, **conflicting_args)

    asyncio.run(scenario())


@pytest.mark.unit
def test_admin_and_core_admin_may_self_approve():
    async def scenario():
        for role in ("admin", "core_admin"):
            repo, owner, plugin = make_repository()
            owner = repo.store.update_user_role(owner["id"], role)
            artifact = await repo.create_artifact(
                {**artifact_payload(plugin, owner), "tree_sha256": "b" * 64}
            )
            aid = artifact["id"]
            await _bind_policy(repo, aid)
            repo.artifacts[aid]["review_status"] = "pending_review"
            approved = await repo.review_action(
                aid,
                action="manual_approve",
                actor={"id": owner["id"], "role": role},
                reason="已人工核对本人名下提交包",
                archive_sha256=artifact["archive_sha256"],
                confirmed=True,
                idempotency_key=f"self-{role}",
            )
            assert approved is not None
            assert approved["review_status"] == "approved"
            decision = next(iter(repo.decisions.values()))
            assert decision["reviewer_user_id"] == owner["id"]
            assert decision["action"] == "manual_approve"

        repo, owner, plugin = make_repository()
        artifact = await repo.create_artifact(
            {**artifact_payload(plugin, owner), "tree_sha256": "b" * 64}
        )
        aid = artifact["id"]
        await _bind_policy(repo, aid)
        repo.artifacts[aid]["review_status"] = "pending_review"
        with pytest.raises(ValueError, match="review_admin_required"):
            await repo.review_action(
                aid,
                action="manual_approve",
                reason="已人工核对提交包",
                archive_sha256=artifact["archive_sha256"],
                confirmed=True,
                actor={"id": owner["id"], "role": "user"},
                idempotency_key="owner-user",
            )

        collab_admin = repo.store.upsert_github_user({"id": "c-admin", "login": "c-admin"})
        repo.store.update_user_role(collab_admin["id"], "admin")
        grant = repo.store.create_plugin_management_grant(
            owner["id"], collab_admin["id"], "selected", [plugin["id"]]
        )
        repo.store.accept_plugin_management_grant(grant["id"], collab_admin["id"])
        with pytest.raises(ValueError, match="self_approval_forbidden"):
            await repo.review_action(
                aid,
                action="manual_approve",
                reason="已人工核对提交包",
                archive_sha256=artifact["archive_sha256"],
                confirmed=True,
                actor={"id": collab_admin["id"], "role": "admin"},
                idempotency_key="collab-admin",
            )
        assert not repo.decisions

    asyncio.run(scenario())


@pytest.mark.parametrize("legacy_ruleset", ["p1.1", "precheck-v2"])
@pytest.mark.unit
def test_retry_rejects_active_external_request_and_incompatible_policy_and_enqueues_precheck_or_diff(
    legacy_ruleset,
):
    async def scenario():
        repo, owner, plugin = make_repository()
        artifact = await repo.create_artifact(
            {**artifact_payload(plugin, owner), "tree_sha256": "b" * 64}
        )
        aid = artifact["id"]

        # 1. Retired policy cannot be retried directly.
        await _bind_policy(repo, aid, _retired_policy_doc())
        repo.artifacts[aid]["review_status"] = "pending_review"
        args = _ReviewActionArgs(
            action="retry_review",
            actor={"id": "admin-1", "role": "admin"},
            reason="重审插件包",
            archive_sha256=artifact["archive_sha256"],
            confirmed=True,
        )
        with pytest.raises(ValueError, match="artifact_policy_incompatible"):
            await repo.review_action(aid, **args, idempotency_key="retry-retired")

        # 2. Active external review blocks retry until terminal.
        compatible_policy = await _bind_policy(repo, aid, _compatible_policy_doc())
        req = await repo.create_external_review_request(
            {
                "request_id": "xrv_active_retry_block",
                "artifact_id": aid,
                "attempt": 1,
                "reviewer_id": "reviewer-lab-1",
                "policy_version_id": compatible_policy["id"],
                "source_snapshot": {"archive_sha256": artifact["archive_sha256"]},
                "target_snapshot": {},
                "request_body": b"{}",
                "request_sha256": "c" * 64,
                "queue_deadline_at": datetime.now(UTC) + timedelta(minutes=30),
                "deadline_at": datetime.now(UTC) + timedelta(minutes=35),
            }
        )
        with pytest.raises(ValueError, match="external_review_active"):
            await repo.review_action(aid, **args, idempotency_key="retry-while-active")

        await repo.update_external_review_request(
            req["request_id"],
            expected_state="active",
            fields={
                "request_state": "terminal",
                "phase": "failed",
                "terminal_status": "failed",
                "terminal_reason": "reviewer_error",
                "finished_at": datetime.now(UTC),
            },
        )

        # A complete manifest cannot make an older ruleset reusable.
        await repo.replace_artifact_files(
            aid,
            [{"path": "main.py", "size_bytes": 10, "sha256": "d" * 64, "is_text": True}],
            "b" * 64,
        )
        legacy_precheck = await repo.create_review_run(
            {
                "artifact_id": aid,
                "type": "precheck",
                "status": "succeeded",
                "ruleset_version": legacy_ruleset,
                "policy_version_id": compatible_policy["id"],
            }
        )
        await repo.review_action(aid, **args, idempotency_key="retry-legacy-precheck")
        assert repo.artifacts[aid]["review_status"] == "prechecking"
        assert repo.runs[legacy_precheck["id"]]["superseded_at"]
        jobs = await repo.list_artifact_jobs(aid)
        assert len(jobs) == 1 and jobs[0]["type"] == "precheck"

        # A current precheck and manifest allow retry to resume at diff.
        current_precheck = await repo.create_review_run(
            {
                "artifact_id": aid,
                "type": "precheck",
                "status": "succeeded",
                "ruleset_version": "precheck-v3",
                "policy_version_id": compatible_policy["id"],
            }
        )
        diff_old = await repo.create_review_run(
            {
                "artifact_id": aid,
                "type": "diff",
                "status": "failed",
                "policy_version_id": compatible_policy["id"],
            }
        )
        shadow = await repo.create_review_run(
            {
                "artifact_id": aid,
                "type": "runtime",
                "tool_name": "runtime-shadow",
                "status": "running",
                "policy_version_id": compatible_policy["id"],
            }
        )
        dispatch = await repo.create_runtime_dispatch(
            {"artifact_id": aid, "run_id": shadow["id"], "request": {}, "request_sha256": "e" * 64}
        )
        running_job = await repo.enqueue_job(
            {
                "artifact_id": aid,
                "type": "diff_graph",
                "stage_name": "diff",
                "idempotency_key": "running-diff",
            }
        )
        repo.jobs[running_job["id"]]["status"] = "running"
        repo.artifacts[aid]["review_status"] = "pending_review"
        with pytest.raises(ValueError, match="review_still_running"):
            await repo.review_action(aid, **args, idempotency_key="retry-running")

        repo.jobs[running_job["id"]]["status"] = "succeeded"
        await repo.review_action(aid, **args, idempotency_key="retry-valid-precheck")

        assert repo.runs[diff_old["id"]]["superseded_at"]
        assert not repo.runs[current_precheck["id"]].get("superseded_at")
        shadow_dispatch = await repo.get_runtime_dispatch(dispatch["id"])
        assert shadow_dispatch is not None
        assert shadow_dispatch["status"] == "queued"
        visible = await repo.list_review_runs(aid, include_shadow=True)
        assert {r["id"] for r in visible} == {current_precheck["id"], shadow["id"]}
        active_jobs = await repo.list_artifact_jobs(aid)
        assert len(active_jobs) == 1
        assert active_jobs[0]["type"] == "diff_graph"
        assert active_jobs[0]["stage_name"] == "diff"
        assert active_jobs[0]["payload"]["stage"] == "diff"
        assert active_jobs[0]["payload"]["tool_version"] == DIFF_TOOL_VERSION
        assert repo.artifacts[aid]["review_status"] == "scanning"

        repo.runs[current_precheck["id"]]["raw_result"] = {
            "runtime_selection": {"image_digest": "sha256:" + "a" * 64}
        }
        repo.artifacts[aid]["review_status"] = "pending_review"
        await repo.review_action(aid, **args, idempotency_key="retry-refresh-runtime")
        assert repo.runs[current_precheck["id"]]["superseded_at"]
        assert [j["type"] for j in await repo.list_artifact_jobs(aid)] == ["precheck"]

    asyncio.run(scenario())


@pytest.mark.unit
def test_manual_routes_and_context_do_not_require_scan_reports(tmp_path):
    repo, owner, plugin = make_repository()
    store = repo.store
    reviewer = store.upsert_github_user({"id": "200", "login": "reviewer", "name": "Reviewer"})
    store.update_user_role(reviewer["id"], "admin")
    settings = load_settings(
        {
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "DATABASE_URL": "postgresql://example.invalid/market",
            "REDIS_URL": "redis://example.invalid/0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
        }
    )
    app = create_app(settings=settings, store=store)
    with TestClient(app) as client:
        repository = app.state.artifact_runtime.repository
        artifact = asyncio.run(
            repository.create_artifact({**artifact_payload(plugin, owner), "tree_sha256": "b" * 64})
        )
        aid = artifact["id"]
        asyncio.run(_bind_policy(repository, aid))
        repository.artifacts[aid]["review_status"] = "processing_failed"
        headers = {"x-dev-github-login": "reviewer"}
        context_url = f"/v1/artifacts/{aid}/review-context"
        action_url = f"/v1/admin/artifacts/{aid}/review-action"
        assert client.get(context_url).status_code == 401
        assert (
            client.get(context_url, headers={"x-dev-github-login": "stranger"}).status_code == 403
        )
        result = client.get(context_url, headers=headers)
        assert result.status_code == 200
        assert "no-store" in result.headers["cache-control"]
        payload = {
            "action": "comment",
            "reason": "<script>文字意见</script>",
            "archive_sha256": artifact["archive_sha256"],
            "idempotency_key": "note-1",
        }
        assert (
            client.post(
                action_url, json=payload, headers={"x-dev-github-login": "alice"}
            ).status_code
            == 403
        )
        result = client.post(action_url, json=payload, headers=headers)
        assert result.status_code == 200
        assert "no-store" in result.headers["cache-control"]
        assert (
            client.get(context_url, headers=headers).json()["decisions"][0]["reason"]
            == payload["reason"]
        )
        payload.update(action="manual_approve", idempotency_key="approve-1")
        assert client.post(action_url, json=payload, headers=headers).status_code == 409
        payload["confirmed"] = True
        result = client.post(action_url, json=payload, headers=headers)
        assert result.status_code == 200
        assert result.json()["artifact"]["review_status"] == "approved"
        assert len(repository.decisions) == 2


@pytest.mark.integration
def test_postgres_first_release_null_and_manual_actions():
    from test_advanced_artifact_postgres import (
        RepositoryStore,
        artifact_payload as pg_payload,
        begin_test_transaction,
        database_url,
        review_policy_payload as pg_policy_payload,
        seed_market,
    )

    async def scenario(url):
        connection, transaction = await begin_test_transaction(url)
        try:
            await seed_market(connection)
            await connection.execute(
                "UPDATE market_plugins SET repo_version='v1.0.0' WHERE id='plugin-1'"
            )
            repo = PgArtifactRepository(RepositoryStore(connection))
            compatible = {
                **pg_policy_payload("4.26.5"),
                "required_stages": ["static", "diff"],
                "runtime_targets": [],
                "malware": {"clamav": False},
                "dependency": {"enabled": False},
            }
            policy_service = ReviewPolicyService(repo)
            policy_actor = {
                "id": "reviewer-1",
                "role": "core_admin",
                "github_login": "reviewer",
            }
            draft = await policy_service.create_draft(
                version="pg-manual-v1",
                policy=compatible,
                actor=policy_actor,
                request_id="pg-manual-policy-create",
                idempotency_key="pg-manual-policy-create",
            )
            policy = await policy_service.activate(
                draft["id"],
                actor=policy_actor,
                request_id="pg-manual-policy-activate",
                idempotency_key="pg-manual-policy-activate",
                reason="Activate manual review test policy",
            )
            artifact = await repo.create_artifact(
                {**pg_payload("a"), "tree_sha256": "b" * 64, "policy_version_id": policy["id"]}
            )
            aid = artifact["id"]
            await connection.execute(
                "UPDATE plugin_artifacts SET review_status='processing_failed' WHERE id=$1", aid
            )
            actual = await repo.get_artifact(aid)
            assert actual is not None
            assert actual["published_version"] is None
            detail = ArtifactDetailResponse.model_validate(
                {"artifact": public_artifact(actual), "runs": [], "findings": [], "decisions": []}
            )
            assert detail.artifact.published_version == ""
            await repo.create_review_run({"artifact_id": aid, "type": "diff", "status": "failed"})
            args = _ReviewArgs(
                actor={"id": "reviewer-1", "role": "admin"},
                reason="核对完成",
                archive_sha256=actual["archive_sha256"],
                confirmed=True,
            )
            shadow = await repo.create_review_run(
                {
                    "artifact_id": aid,
                    "type": "runtime",
                    "status": "running",
                    "tool_name": "runtime-shadow",
                }
            )
            await repo.create_runtime_dispatch(
                {
                    "id": "dispatch-shadow",
                    "artifact_id": aid,
                    "run_id": shadow["id"],
                    "request": {},
                    "request_sha256": "c" * 64,
                }
            )
            await repo.enqueue_job(
                {
                    "artifact_id": aid,
                    "type": "runtime_collect",
                    "stage_name": "runtime:shadow",
                    "idempotency_key": "collect-shadow",
                }
            )
            req = await repo.create_external_review_request(
                {
                    "request_id": "xrv_pg_manual_1",
                    "artifact_id": aid,
                    "attempt": 1,
                    "reviewer_id": "reviewer-lab-1",
                    "policy_version_id": policy["id"],
                    "source_snapshot": {"archive_sha256": actual["archive_sha256"]},
                    "target_snapshot": {},
                    "request_body": b"{}",
                    "request_sha256": "d" * 64,
                    "queue_deadline_at": datetime.now(UTC) + timedelta(minutes=30),
                    "deadline_at": datetime.now(UTC) + timedelta(minutes=35),
                }
            )
            with pytest.raises(ValueError, match="external_review_active"):
                await repo.review_action(
                    aid, action="retry_review", idempotency_key="retry-pg-blocked", **args
                )
            await repo.update_external_review_request(
                req["request_id"],
                expected_state="active",
                fields={
                    "request_state": "terminal",
                    "phase": "failed",
                    "terminal_status": "failed",
                    "terminal_reason": "reviewer_error",
                    "finished_at": datetime.now(UTC),
                },
            )
            retried = await repo.review_action(
                aid, action="retry_review", idempotency_key="retry-pg", **args
            )
            assert retried is not None
            assert retried["review_status"] == "prechecking"
            assert await repo.list_review_runs(aid) == []

            # Simulate precheck completing so external review starts in scanning state,
            # then verify manual_approve closes the active external request atomically.
            await connection.execute(
                "UPDATE plugin_artifacts SET review_status='scanning' WHERE id=$1", aid
            )
            await repo.create_external_review_request(
                {
                    "request_id": "xrv_pg_manual_2",
                    "artifact_id": aid,
                    "attempt": 2,
                    "reviewer_id": "reviewer-lab-1",
                    "policy_version_id": policy["id"],
                    "source_snapshot": {"archive_sha256": actual["archive_sha256"]},
                    "target_snapshot": {},
                    "request_body": b"{}",
                    "request_sha256": "e" * 64,
                    "queue_deadline_at": datetime.now(UTC) + timedelta(minutes=30),
                    "deadline_at": datetime.now(UTC) + timedelta(minutes=35),
                }
            )
            approved = await repo.review_action(
                aid, action="manual_approve", idempotency_key="approve-pg", **args
            )
            assert approved is not None
            assert approved["review_status"] == "approved"
            closed_req = await repo.get_external_review_request("xrv_pg_manual_2")
            assert closed_req is not None
            assert closed_req["request_state"] == "terminal"
            assert closed_req["terminal_status"] == "manual_decided"
            assert [r["id"] for r in await repo.list_review_runs(aid, include_shadow=True)] == [
                shadow["id"]
            ]
            shadow_dispatch = await repo.get_runtime_dispatch("dispatch-shadow")
            assert shadow_dispatch is not None
            assert shadow_dispatch["status"] == "queued"
            assert (await repo.claim_runtime_dispatches("runner", 1, 60))[0][
                "id"
            ] == "dispatch-shadow"
            event = await connection.fetchrow(
                "SELECT * FROM outbox_events WHERE aggregate_id=$1 AND event_type='artifact_approved'",
                aid,
            )
            assert event and event["payload"]["reason"] == args["reason"]
            await repo.review_action(
                aid, action="manual_approve", idempotency_key="approve-pg", **args
            )
            assert (
                await connection.fetchval(
                    "SELECT count(*) FROM artifact_jobs WHERE artifact_id=$1 AND type='publish'",
                    aid,
                )
                == 1
            )
            assert (
                await connection.fetchval(
                    "SELECT count(*) FROM review_runs WHERE artifact_id=$1 AND status='failed'", aid
                )
                == 1
            )
        finally:
            await transaction.rollback()
            await connection.close()

    asyncio.run(scenario(database_url()))


@pytest.mark.parametrize(
    "change,code",
    [
        ({"confirmed": False}, "review_confirmation_required"),
        ({"archive_sha256": "c" * 64}, "artifact_identity_changed"),
        ({"reason": " "}, "review_reason_required"),
        ({"actor": {"id": "user", "role": "user"}}, "review_admin_required"),
    ],
)
@pytest.mark.unit
def test_manual_approval_rejects_invalid_commands_without_side_effects(change, code):
    async def scenario():
        repo, owner, plugin = make_repository()
        artifact = await repo.create_artifact(
            {**artifact_payload(plugin, owner), "tree_sha256": "b" * 64}
        )
        repo.artifacts[artifact["id"]]["review_status"] = "processing_failed"
        args = _ReviewCommand(
            action="manual_approve",
            actor={"id": "admin", "role": "admin"},
            reason="人工检查",
            archive_sha256=artifact["archive_sha256"],
            confirmed=True,
            idempotency_key="invalid",
        )
        args.update(change)
        with pytest.raises(ValueError, match=code):
            await repo.review_action(artifact["id"], **args)
        assert not repo.decisions and not repo.jobs

    asyncio.run(scenario())


@pytest.mark.unit
def test_rerun_releases_routing_dedupe_keys_and_dispatches_new_external_attempt():
    from test_artifact_orchestration import _compatible_policy_payload, _review_fixture

    async def scenario():
        repo, artifact, policy = await _review_fixture(_compatible_policy_payload())
        aid = artifact["id"]
        orchestrator = ReviewOrchestrator(repo, external_review_settings=_external_settings())

        await orchestrator.reconcile(aid)
        first_req = (await repo.list_external_review_requests(aid))[0]
        await repo.update_external_review_request(
            first_req["request_id"],
            expected_state="active",
            fields={
                "request_state": "terminal",
                "phase": "completed",
                "terminal_status": "completed",
                "terminal_reason": "",
                "finished_at": datetime.now(UTC) - timedelta(seconds=10),
            },
        )
        first_route = await orchestrator.reconcile(aid)
        old_route = first_route.route_job_id
        assert old_route is not None

        repo.artifacts[aid]["review_status"] = "pending_review"
        await repo.review_action(
            aid,
            action="retry_review",
            actor={"id": "admin", "role": "admin"},
            reason="修复后重跑",
            archive_sha256=artifact["archive_sha256"],
            confirmed=True,
            idempotency_key="retry-external-route",
        )
        jobs = await repo.claim_jobs("rescan", 1, 60)
        assert jobs[0]["type"] == "diff_graph"
        assert jobs[0]["payload"]["stage"] == "diff"
        await repo.create_review_run(
            {
                "artifact_id": aid,
                "type": "diff",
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
        await repo.complete_job(jobs[0]["id"], "rescan")

        second_dispatch = await orchestrator.reconcile(aid)
        assert second_dispatch.route_job_id is None
        assert len(second_dispatch.enqueued_job_ids) == 1
        requests = await repo.list_external_review_requests(aid)
        assert [item["attempt"] for item in requests] == [2, 1]

        second_req = requests[0]
        await repo.update_external_review_request(
            second_req["request_id"],
            expected_state="active",
            fields={
                "request_state": "terminal",
                "phase": "completed",
                "terminal_status": "completed",
                "terminal_reason": "",
                "finished_at": datetime.now(UTC),
            },
        )
        second_route = await orchestrator.reconcile(aid)
        assert second_route.route_job_id is not None
        assert second_route.route_job_id != old_route

    asyncio.run(scenario())


@pytest.mark.unit
def test_manual_approve_omits_cdn_generation_for_unbound_git_and_withdraws_stale_cdn() -> None:
    async def scenario() -> None:
        repo, owner, plugin = make_repository()
        repo.store.update_plugin_metadata(plugin["id"], {"cdn_enabled": False, "cdn_generation": 0})
        ordinary = await repo.create_artifact(artifact_payload(plugin, owner, "a"))
        repo.artifacts[ordinary["id"]].update(
            review_status=ReviewStatus.PENDING_REVIEW.value,
            tree_sha256="b" * 64,
        )
        approved = await repo.review_action(
            ordinary["id"],
            action="manual_approve",
            actor={"id": "admin-1", "role": "admin"},
            reason="普通 Git 包核对通过",
            archive_sha256=ordinary["archive_sha256"],
            confirmed=True,
            idempotency_key="ordinary-git-approve",
        )
        assert approved is not None and approved["review_status"] == ReviewStatus.APPROVED.value
        publish_jobs = [
            job
            for job in repo.jobs.values()
            if job["artifact_id"] == ordinary["id"] and job["type"] == "publish"
        ]
        assert len(publish_jobs) == 1
        assert "cdn_generation" not in publish_jobs[0]["payload"]

        stale_digest = "c" * 64
        snapshot = {
            "observed_version": "v1.0.0",
            "package_version": "v1.0.0",
            "normalized_package_version": "1.0.0",
            "source_repo": plugin["repo"],
            "source_ref": "",
            "source_commit_sha": "",
            "source_target": None,
            "archive_sha256": stale_digest,
            "cdn_generation": 1,
        }
        proof = {
            "mode": "cdn_subscription",
            "user_id": owner["id"],
            "acting_user_id": owner["id"],
            "plugin_owner_user_id": owner["id"],
        }
        stale_payload = {
            **artifact_payload(plugin, owner, "c"),
            "tree_sha256": "d" * 64,
            "submitted_by_snapshot": {
                "review_snapshot": snapshot,
                "repository_authorization": proof,
            },
        }
        repo.store.update_plugin_metadata(plugin["id"], {"cdn_enabled": False, "cdn_generation": 2})
        stale = await repo.create_artifact(stale_payload)
        repo.artifacts[stale["id"]]["review_status"] = ReviewStatus.PENDING_REVIEW.value
        running = await repo.enqueue_job(
            {
                "artifact_id": stale["id"],
                "type": "diff_graph",
                "idempotency_key": "stale-cdn-diff",
            }
        )
        run = await repo.create_review_run(
            {"artifact_id": stale["id"], "type": "runtime", "status": "running"}
        )
        dispatch = await repo.create_runtime_dispatch(
            {"artifact_id": stale["id"], "run_id": run["id"], "request_sha256": "a" * 64}
        )
        request = await repo.create_external_review_request(
            {
                "request_id": "stale-cdn-external",
                "artifact_id": stale["id"],
                "attempt": 1,
                "reviewer_id": "reviewer-1",
                "policy_version_id": "policy-stale",
                "source_snapshot": {},
                "target_snapshot": {},
                "request_body": b"{}",
                "request_sha256": "e" * 64,
                "queue_deadline_at": datetime.now(UTC) + timedelta(minutes=30),
                "deadline_at": datetime.now(UTC) + timedelta(minutes=35),
            }
        )
        withdrawn = await repo.review_action(
            stale["id"],
            action="manual_approve",
            actor={"id": "admin-1", "role": "admin"},
            reason="旧 CDN 包已失效",
            archive_sha256=stale["archive_sha256"],
            confirmed=True,
            idempotency_key="stale-cdn-approve",
        )
        assert withdrawn is not None and withdrawn["review_status"] == ReviewStatus.WITHDRAWN.value
        assert [
            job
            for job in repo.jobs.values()
            if job["artifact_id"] == stale["id"] and job["type"] == "publish"
        ] == []
        code = "cdn_disabled_or_changed"
        message = "CDN 已关闭或授权已变化"
        job = repo.jobs[running["id"]]
        assert job["status"] == JobStatus.CANCELLED.value
        assert (job["last_error_code"], job["last_error"]) == (code, message)
        (cancelled_run,) = await repo.list_review_runs(stale["id"])
        assert cancelled_run["status"] == "cancelled"
        assert (cancelled_run["error_code"], cancelled_run["summary"]) == (code, message)
        late_run = await repo.complete_review_run(
            run["id"], {"status": "succeeded", "summary": "迟到的审查结果"}
        )
        assert late_run == cancelled_run
        assert await repo.list_review_runs(stale["id"]) == [cancelled_run]
        cancelled_dispatch = repo.dispatches[dispatch["id"]]
        assert (cancelled_dispatch["error_code"], cancelled_dispatch["error_message"]) == (
            code,
            message,
        )
        closed = await repo.get_external_review_request(request["request_id"])
        assert closed is not None and closed["request_state"] == "cancelled"
        assert closed["terminal_reason"] == code
        decision = next(
            item for item in repo.decisions.values() if item["artifact_id"] == stale["id"]
        )
        assert decision["to_status"] == ReviewStatus.WITHDRAWN.value
        assert decision["metadata"]["request_sha256"]
        assert decision["metadata"]["withdrawn_reason"] == code
        repeated = await repo.review_action(
            stale["id"],
            action="manual_approve",
            actor={"id": "admin-1", "role": "admin"},
            reason="旧 CDN 包已失效",
            archive_sha256=stale["archive_sha256"],
            confirmed=True,
            idempotency_key="stale-cdn-approve",
        )
        assert repeated is not None and repeated["review_status"] == ReviewStatus.WITHDRAWN.value
        assert (
            len([item for item in repo.decisions.values() if item["artifact_id"] == stale["id"]])
            == 1
        )

        old_approve_payload = {
            **artifact_payload(plugin, owner, "f"),
            "tree_sha256": "f" * 64,
            "submitted_by_snapshot": {
                "review_snapshot": {**snapshot, "archive_sha256": "f" * 64},
                "repository_authorization": proof,
            },
        }
        old = await repo.create_artifact(old_approve_payload)
        repo.artifacts[old["id"]]["review_status"] = ReviewStatus.PENDING_REVIEW.value
        old_run = await repo.create_review_run({"artifact_id": old["id"], "type": "static"})
        old_result = await repo.approve_artifact(
            old["id"],
            reviewer={"id": "admin-1", "role": "admin"},
            reason="旧入口核对",
            expected_version=old["version"],
            expected_archive_sha256=old["archive_sha256"],
            idempotency_key="stale-cdn-old-approve",
        )
        assert (
            old_result is not None and old_result["review_status"] == ReviewStatus.WITHDRAWN.value
        )
        assert repo.runs[old_run["id"]]["error_code"] == code
        assert [
            job
            for job in repo.jobs.values()
            if job["artifact_id"] == old["id"] and job["type"] == "publish"
        ] == []

    asyncio.run(scenario())
