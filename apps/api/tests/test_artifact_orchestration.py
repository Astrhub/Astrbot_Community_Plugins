from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import pytest

from app.artifacts import jobs as jobs_module
from app.artifacts.archive import ArchivePrechecker
from app.artifacts.diff import DIFF_TOOL_VERSION
from app.artifacts.jobs import ArtifactJobRunner
from app.artifacts.notifications import ArtifactNotificationDispatcher
from app.artifacts.models import JobStatus, JobType
from app.artifacts.orchestration import (
    ROUTING_STAGE_NAME,
    ReviewOrchestrator,
    StageState,
    review_run_type_for_job,
)
from app.artifacts.policy import ReviewPolicyStage, review_policy_sha256
from app.artifacts.repository import ArtifactRepository, InMemoryArtifactRepository
from app.artifacts.stages import (
    DiffGraphStage,
    PrecheckStage,
    RoutingStage,
    StageContext,
    StageOutcome,
)
from app.artifacts.storage import ArtifactStorage
from app.config import ExternalReviewSettings, load_settings
from app.store import InMemoryMarketStore

pytestmark = pytest.mark.unit


def _compatible_policy_payload(
    *,
    stages: list[str] | None = None,
    runtime_targets: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    required = stages or ["static", "diff", "archive_verify"]
    return {
        "schema_version": "1",
        "required_stages": required,
        "runtime_targets": runtime_targets or [],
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


def _external_settings() -> ExternalReviewSettings:
    market_key = Ed25519PrivateKey.generate()
    peer_key = Ed25519PrivateKey.generate()
    market_pem = market_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    peer_pub_pem = (
        peer_key.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )
    return load_settings(
        {
            "EXTERNAL_REVIEW_ENDPOINT": "https://reviewer.example.test",
            "EXTERNAL_REVIEW_CALLBACK_URL": "https://market.example.test/v1/internal/artifacts/review-callback",
            "EXTERNAL_REVIEW_REVIEWER_ID": "reviewer-lab-1",
            "EXTERNAL_REVIEW_SIGNING_KEY_ID": "market-k1",
            "EXTERNAL_REVIEW_SIGNING_PRIVATE_KEY": market_pem,
            "EXTERNAL_REVIEW_PEER_PUBLIC_KEYS": json.dumps(
                {"reviewer-lab-1": {"rev-k1": peer_pub_pem}}
            ),
        }
    ).artifacts.external_review


async def _review_fixture(
    policy_payload: dict[str, Any],
    *,
    with_precheck: bool = True,
    with_diff: bool = True,
) -> tuple[InMemoryArtifactRepository, dict[str, Any], dict[str, Any]]:
    store = InMemoryMarketStore()
    repository = InMemoryArtifactRepository(store=store)
    owner = store.upsert_github_user({"id": "owner-1", "login": "alice", "name": "Alice"})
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
    policy = await repository.create_review_policy(
        {
            "version": "orchestration-policy-v1",
            "schema_version": "1",
            "status": "active",
            "is_default": True,
            "policy": policy_payload,
            "policy_sha256": review_policy_sha256(policy_payload),
            "validation_summary": {"valid": True},
            "validated_at": datetime.now(UTC).isoformat(),
            "activated_at": datetime.now(UTC).isoformat(),
        }
    )
    artifact = await repository.create_artifact(
        {
            "plugin_id": plugin["id"],
            "source_type": "upload",
            "source_repo": plugin["repo"],
            "source_ref": "main",
            "version": "v1.0.0",
            "normalized_version": "1.0.0",
            "archive_sha256": "a" * 64,
            "tree_sha256": "b" * 64,
            "size_bytes": 123,
            "quarantine_key": "quarantine/artifact.zip",
            "submitted_by": owner["id"],
            "policy_version_id": policy["id"],
        }
    )
    await repository.transition_review_status(artifact["id"], "prechecking")
    artifact = await repository.transition_review_status(artifact["id"], "scanning")
    assert artifact is not None
    if with_precheck:
        await repository.replace_artifact_files(
            artifact["id"],
            [{"path": "main.py", "size_bytes": 10, "sha256": "c" * 64, "is_text": True}],
            "b" * 64,
        )
        await repository.create_review_run(
            {
                "artifact_id": artifact["id"],
                "type": "precheck",
                "status": "succeeded",
                "attempt": 1,
                "ruleset_version": "precheck-v3",
                "tool_name": "precheck",
                "tool_version": "precheck-v2",
                "policy_version_id": policy["id"],
                "coverage": {"outcome": "completed", "stage_name": "precheck"},
                "raw_result": {"metadata": {"name": plugin["name"], "version": "v1.0.0"}},
            }
        )
    if with_diff:
        await repository.create_review_run(
            {
                "artifact_id": artifact["id"],
                "type": "diff",
                "status": "succeeded",
                "attempt": 1,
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
    return repository, artifact, policy


def test_default_runner_configures_single_track_stages_and_diff_tool() -> None:
    repository = InMemoryArtifactRepository()
    runner = ArtifactJobRunner(
        repository=cast(ArtifactRepository, repository),
        storage=cast(ArtifactStorage, object()),
        prechecker=cast(ArchivePrechecker, object()),
        worker_id="single-track-worker",
        lease_seconds=60,
        poll_seconds=1,
        advanced_review_enabled=True,
    )

    assert set(runner._review_stages) == {
        JobType.PRECHECK.value,
        JobType.DIFF_GRAPH.value,
        JobType.ROUTE_REVIEW.value,
    }
    assert isinstance(runner._review_stages[JobType.PRECHECK.value], PrecheckStage)
    assert isinstance(runner._review_stages[JobType.DIFF_GRAPH.value], DiffGraphStage)
    assert isinstance(runner._review_stages[JobType.ROUTE_REVIEW.value], RoutingStage)
    assert runner.review_orchestrator.tool_snapshots[ReviewPolicyStage.DIFF].version == (
        DIFF_TOOL_VERSION
    )


def test_review_run_type_mapping_covers_main_site_and_external_jobs() -> None:
    assert review_run_type_for_job({"type": JobType.PRECHECK.value}) == "precheck"
    assert (
        review_run_type_for_job({"type": JobType.DIFF_GRAPH.value, "payload": {"stage": "diff"}})
        == "diff"
    )
    assert (
        review_run_type_for_job({"type": JobType.DIFF_GRAPH.value, "stage_name": "import_graph"})
        is None
    )
    assert review_run_type_for_job({"type": JobType.ROUTE_REVIEW.value}) == ROUTING_STAGE_NAME
    assert review_run_type_for_job({"type": JobType.EXTERNAL_REVIEW_DISPATCH.value}) is None
    assert review_run_type_for_job({"type": JobType.EXTERNAL_REVIEW_RECONCILE.value}) is None


def test_incompatible_policy_with_retired_stages_blocks_dispatch() -> None:
    async def scenario(retired_policy: dict[str, Any]) -> Any:
        repository, artifact, _ = await _review_fixture(retired_policy)
        orchestrator = ReviewOrchestrator(repository, external_review_settings=_external_settings())
        return await orchestrator.reconcile(artifact["id"])

    with_clamav = _compatible_policy_payload(stages=["static", "clamav"])
    with_clamav["malware"] = {"clamav": True}
    with_llm = _compatible_policy_payload(stages=["static", "llm_package"])
    with_llm["llm"] = {
        "enabled": True,
        "model": "legacy-model",
        "max_tokens": 1000,
        "max_cost_microusd": 1000,
        "input_cost_microusd_per_million_tokens": 1000,
        "output_cost_microusd_per_million_tokens": 1000,
    }

    res_clamav = asyncio.run(scenario(with_clamav))
    res_llm = asyncio.run(scenario(with_llm))

    assert res_clamav.stage_states == {"policy": StageState.BLOCKED}
    assert res_clamav.waiting_on == ("artifact_policy_incompatible",)
    assert res_clamav.blocked_reason.startswith("artifact_policy_incompatible:")
    assert "clamav" in res_clamav.blocked_reason
    assert res_clamav.enqueued_job_ids == ()

    assert res_llm.stage_states == {"policy": StageState.BLOCKED}
    assert "llm_package" in res_llm.blocked_reason
    assert res_llm.enqueued_job_ids == ()


def test_orchestrator_enqueues_missing_diff_once_and_blocks_without_external_config() -> None:
    async def scenario() -> tuple[Any, Any, Any, list[dict[str, Any]]]:
        repository, artifact, policy = await _review_fixture(
            _compatible_policy_payload(), with_diff=False
        )
        orchestrator = ReviewOrchestrator(repository, external_review_settings=None)
        first = await orchestrator.reconcile(artifact["id"])
        second = await orchestrator.reconcile(artifact["id"])

        claimed = await repository.claim_jobs("diff-worker", 1, 60)
        await repository.create_review_run(
            {
                "artifact_id": artifact["id"],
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
        await repository.complete_job(claimed[0]["id"], "diff-worker")
        unconfigured = await orchestrator.reconcile(artifact["id"])
        return first, second, unconfigured, await repository.list_artifact_jobs(artifact["id"])

    first, second, unconfigured, jobs = asyncio.run(scenario())

    assert first.stage_states == {"diff": StageState.RUNNING}
    assert len(first.enqueued_job_ids) == 1
    assert second.enqueued_job_ids == ()
    assert [job["type"] for job in jobs] == [JobType.DIFF_GRAPH.value]
    assert unconfigured.stage_states == {
        "diff": StageState.COMPLETED,
        "external_review": StageState.DEGRADED,
    }
    assert unconfigured.blocked_reason == "external_review_not_configured"
    assert unconfigured.enqueued_job_ids == ()


def test_concurrent_reconcile_atomically_registers_single_external_request_and_dispatch() -> None:
    async def scenario() -> tuple[list[Any], list[dict[str, Any]], list[dict[str, Any]]]:
        repository, artifact, _ = await _review_fixture(_compatible_policy_payload())
        orchestrator = ReviewOrchestrator(repository, external_review_settings=_external_settings())
        results = await asyncio.gather(*(orchestrator.reconcile(artifact["id"]) for _ in range(12)))
        return (
            results,
            await repository.list_external_review_requests(artifact["id"]),
            await repository.list_artifact_jobs(artifact["id"]),
        )

    results, requests, jobs = asyncio.run(scenario())

    assert len(requests) == 1
    assert requests[0]["phase"] == "pending_dispatch"
    assert requests[0]["request_state"] == "active"
    dispatch_jobs = [job for job in jobs if job["type"] == JobType.EXTERNAL_REVIEW_DISPATCH.value]
    assert len(dispatch_jobs) == 1
    assert sum(len(item.enqueued_job_ids) for item in results) == 1
    assert all(item.stage_states["external_review"] == StageState.RUNNING for item in results)


def test_orchestrator_recovers_missing_pending_dispatch_job_and_surfaces_failed_dispatch() -> None:
    async def scenario() -> tuple[Any, Any, list[dict[str, Any]]]:
        repository, artifact, _ = await _review_fixture(_compatible_policy_payload())
        orchestrator = ReviewOrchestrator(repository, external_review_settings=_external_settings())
        initial = await orchestrator.reconcile(artifact["id"])
        assert len(initial.enqueued_job_ids) == 1
        dispatch_job_id = initial.enqueued_job_ids[0]
        del repository.jobs[dispatch_job_id]

        recovered = await orchestrator.reconcile(artifact["id"])
        assert len(recovered.enqueued_job_ids) == 1
        requeued_id = recovered.enqueued_job_ids[0]
        repository.jobs[requeued_id]["status"] = JobStatus.FAILED.value
        repository.jobs[requeued_id]["last_error_code"] = "external_review_http_error"

        failed = await orchestrator.reconcile(artifact["id"])
        return recovered, failed, await repository.list_artifact_jobs(artifact["id"])

    recovered, failed, jobs = asyncio.run(scenario())

    assert recovered.stage_states["external_review"] == StageState.RUNNING
    assert failed.stage_states["external_review"] == StageState.FAILED
    assert failed.blocked_reason == "external_review_http_error"
    assert len(jobs) == 1
    assert jobs[0]["type"] == JobType.EXTERNAL_REVIEW_DISPATCH.value


def test_terminal_request_enqueues_route_review_once_and_resets_after_retry_or_migrate() -> None:
    async def scenario() -> tuple[list[Any], list[dict[str, Any]], Any, list[dict[str, Any]]]:
        repository, artifact, policy = await _review_fixture(_compatible_policy_payload())
        settings = _external_settings()
        orchestrator = ReviewOrchestrator(repository, external_review_settings=settings)
        await orchestrator.reconcile(artifact["id"])
        req = (await repository.list_external_review_requests(artifact["id"]))[0]
        await repository.update_external_review_request(
            req["request_id"],
            expected_state="active",
            fields={
                "request_state": "terminal",
                "phase": "completed",
                "terminal_status": "completed",
                "terminal_reason": "",
                "finished_at": datetime.now(UTC),
            },
        )
        # Ensure clock ordering puts retry_review after finished_at
        old_finished = repository.external_review_requests[req["request_id"]]["finished_at"]
        repository.external_review_requests[req["request_id"]]["finished_at"] = (
            old_finished - timedelta(seconds=10)
        )

        route_results = await asyncio.gather(
            *(orchestrator.reconcile(artifact["id"]) for _ in range(8))
        )
        jobs_before_retry = await repository.list_artifact_jobs(artifact["id"])

        # After retry_review, the prior terminal request is superseded by decision timestamp.
        await repository.review_action(
            artifact["id"],
            action="retry_review",
            actor={"id": "admin-1", "role": "admin"},
            reason="重审此插件",
            archive_sha256=artifact["archive_sha256"],
            confirmed=True,
            idempotency_key="retry-after-terminal",
        )
        # Complete the newly enqueued diff job, then reconcile should dispatch attempt 2.
        diff_job = (await repository.claim_jobs("retry-diff-worker", 1, 60))[0]
        assert diff_job["type"] == JobType.DIFF_GRAPH.value
        await repository.create_review_run(
            {
                "artifact_id": artifact["id"],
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
        await repository.complete_job(diff_job["id"], "retry-diff-worker")

        redispatched = await orchestrator.reconcile(artifact["id"])
        return (
            route_results,
            jobs_before_retry,
            redispatched,
            await repository.list_external_review_requests(artifact["id"]),
        )

    route_results, jobs_before_retry, redispatched, requests = asyncio.run(scenario())

    assert len({res.route_job_id for res in route_results}) == 1
    assert route_results[0].route_job_id is not None
    assert sum(j["type"] == JobType.ROUTE_REVIEW.value for j in jobs_before_retry) == 1
    assert redispatched.route_job_id is None
    assert redispatched.stage_states["external_review"] == StageState.RUNNING
    assert len(redispatched.enqueued_job_ids) == 1
    assert [req["attempt"] for req in requests] == [2, 1]
    assert requests[0]["request_state"] == "active"


def test_succeeded_diff_job_without_run_is_marked_failed() -> None:
    async def scenario() -> Any:
        repository, artifact, _ = await _review_fixture(
            _compatible_policy_payload(), with_diff=False
        )
        orchestrator = ReviewOrchestrator(repository, external_review_settings=_external_settings())
        await orchestrator.reconcile(artifact["id"])
        claimed = await repository.claim_jobs("lost-result-worker", 1, 60)
        assert claimed[0]["stage_name"] == "diff"
        assert await repository.complete_job(claimed[0]["id"], "lost-result-worker") is True
        return await orchestrator.reconcile(artifact["id"])

    result = asyncio.run(scenario())

    assert result.stage_states == {"diff": StageState.FAILED}
    assert result.blocked_reason == "diff_job_failed_without_run"


def test_routing_ack_loss_is_idempotently_recovered(tmp_path: Path) -> None:
    async def scenario() -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        repository, artifact, policy = await _review_fixture(
            _compatible_policy_payload(stages=["static", "diff"])
        )
        await repository.create_review_run(
            {
                "artifact_id": artifact["id"],
                "type": "static",
                "status": "succeeded",
                "tool_name": "static",
                "tool_version": "static-v3",
                "policy_version_id": policy["id"],
                "coverage": {"outcome": "completed", "stage_name": "static", "complete": True},
            }
        )
        await repository.create_external_review_request(
            {
                "request_id": "xrv_route_recover",
                "artifact_id": artifact["id"],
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
        await repository.update_external_review_request(
            "xrv_route_recover",
            expected_state="active",
            fields={
                "request_state": "terminal",
                "phase": "completed",
                "terminal_status": "completed",
                "terminal_reason": "",
                "finished_at": datetime.now(UTC),
            },
        )
        result = await ReviewOrchestrator(
            repository, external_review_settings=_external_settings()
        ).reconcile(artifact["id"])
        assert result.route_job_id is not None
        claimed = await repository.claim_jobs("lost-ack-worker", 1, 60)
        assert claimed[0]["type"] == JobType.ROUTE_REVIEW.value
        runner = ArtifactJobRunner(
            repository=repository,
            storage=cast(ArtifactStorage, object()),
            prechecker=cast(ArchivePrechecker, object()),
            worker_id="routing-recovery-worker",
            lease_seconds=60,
            poll_seconds=1,
            advanced_review_enabled=True,
        )
        await runner._run_review_stage(claimed[0])
        repository.jobs[claimed[0]["id"]]["lease_expires_at"] = "2000-01-01T00:00:00+00:00"
        assert await runner.run_once() == 1
        current = await repository.get_artifact(artifact["id"])
        assert current is not None
        return (
            current,
            await repository.list_review_runs(artifact["id"]),
            list(repository.outbox.values()),
        )

    artifact, runs, outbox = asyncio.run(scenario())

    routing_runs = [run for run in runs if run["type"] == "routing"]
    assert artifact["review_status"] == "pending_review"
    assert artifact["automated_review_completed_at"] is not None
    assert len(routing_runs) == 1
    assert routing_runs[0]["status"] == "succeeded"
    assert sum(event["event_type"] == "artifact_pending_review" for event in outbox) == 1


class _AttemptStage:
    job_type = JobType.DIFF_GRAPH.value

    async def execute(self, context: StageContext) -> StageOutcome:
        payload = context.job["payload"]
        run = await context.repository.create_review_run(
            {
                "artifact_id": context.artifact["id"],
                "type": "diff",
                "status": "running",
                "attempt": context.attempt,
                "tool_name": "diff",
                "tool_version": payload["tool_version"],
                "policy_version_id": context.artifact["policy_version_id"],
                "coverage": {"stage_name": "diff"},
            }
        )
        if context.attempt == 1:
            return StageOutcome.retryable_failure("temporary_failure", "retry the stage")
        await context.repository.complete_review_run(
            run["id"],
            {
                "status": "succeeded",
                "summary": "recovered",
                "coverage": {
                    "outcome": "completed",
                    "stage_name": "diff",
                    "complete": True,
                    "full_review_required": False,
                    "current_tree_sha256": context.artifact["tree_sha256"],
                    "requested_base_artifact_id": context.artifact.get("base_artifact_id"),
                    "compared_base_artifact_id": None,
                },
            },
        )
        return StageOutcome.completed("recovered")


def test_retry_and_expired_lease_create_new_run_attempts() -> None:
    async def run_explicit_retry() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        repository, artifact, policy = await _review_fixture(
            _compatible_policy_payload(), with_diff=False
        )
        job = await repository.enqueue_job(
            {
                "artifact_id": artifact["id"],
                "type": JobType.DIFF_GRAPH.value,
                "payload": {"stage": "diff", "tool_version": DIFF_TOOL_VERSION},
                "max_attempts": 3,
                "idempotency_key": "explicit-retry-stage",
                "policy_version_id": policy["id"],
                "stage_name": "diff",
            }
        )
        runner = _attempt_runner(repository)
        await runner.run_once()
        repository.jobs[job["id"]]["available_at"] = datetime.now(UTC).isoformat()
        await runner.run_once()
        return await repository.list_review_runs(artifact["id"]), repository.jobs[job["id"]]

    async def run_lease_recovery() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        repository, artifact, policy = await _review_fixture(
            _compatible_policy_payload(), with_diff=False
        )
        job = await repository.enqueue_job(
            {
                "artifact_id": artifact["id"],
                "type": JobType.DIFF_GRAPH.value,
                "payload": {"stage": "diff", "tool_version": DIFF_TOOL_VERSION},
                "max_attempts": 3,
                "idempotency_key": "lease-recovery-stage",
                "policy_version_id": policy["id"],
                "stage_name": "diff",
            }
        )
        claimed = await repository.claim_jobs("crashed-worker", 1, 60)
        assert claimed[0]["attempts"] == 1
        await repository.create_review_run(
            {
                "artifact_id": artifact["id"],
                "type": "diff",
                "status": "running",
                "attempt": 1,
                "tool_name": "diff",
                "tool_version": DIFF_TOOL_VERSION,
                "policy_version_id": policy["id"],
                "coverage": {"stage_name": "diff"},
            }
        )
        repository.jobs[job["id"]]["lease_expires_at"] = "2000-01-01T00:00:00+00:00"
        await _attempt_runner(repository).run_once()
        return await repository.list_review_runs(artifact["id"]), repository.jobs[job["id"]]

    retry_runs, retry_job = asyncio.run(run_explicit_retry())
    lease_runs, lease_job = asyncio.run(run_lease_recovery())

    assert [(run["attempt"], run["status"]) for run in retry_runs if run["type"] == "diff"] == [
        (1, "failed"),
        (2, "succeeded"),
    ]
    assert retry_job["status"] == "succeeded"
    assert [(run["attempt"], run["status"]) for run in lease_runs if run["type"] == "diff"] == [
        (1, "failed"),
        (2, "succeeded"),
    ]
    assert lease_job["status"] == "succeeded"


def _attempt_runner(repository: InMemoryArtifactRepository) -> ArtifactJobRunner:
    stage = _AttemptStage()
    return ArtifactJobRunner(
        repository=cast(ArtifactRepository, repository),
        storage=cast(ArtifactStorage, object()),
        prechecker=cast(ArchivePrechecker, object()),
        worker_id="recovery-worker",
        lease_seconds=60,
        poll_seconds=1,
        review_stages={stage.job_type: stage},
    )


def test_runner_skips_idle_refresh_and_throttles_heartbeats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        repository = InMemoryArtifactRepository()
        current_time = datetime.now(UTC) + timedelta(seconds=1)
        refresh_calls: list[str] = []
        claim_calls: list[str] = []
        heartbeat_calls: list[dict[str, Any]] = []

        async def storage_refresh() -> None:
            refresh_calls.append("refresh")

        original_claim_jobs = repository.claim_jobs
        original_publish = repository.upsert_review_worker_heartbeat

        async def recorded_claim_jobs(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            claim_calls.append("claim")
            return await original_claim_jobs(*args, **kwargs)

        async def recorded_publish(**kwargs: Any) -> dict[str, Any]:
            heartbeat_calls.append(dict(kwargs))
            return await original_publish(**kwargs)

        monkeypatch.setattr(repository, "claim_jobs", recorded_claim_jobs)
        monkeypatch.setattr(repository, "upsert_review_worker_heartbeat", recorded_publish)
        runner = ArtifactJobRunner(
            repository=repository,
            storage=cast(ArtifactStorage, object()),
            prechecker=cast(ArchivePrechecker, object()),
            worker_id="idle-worker",
            lease_seconds=60,
            poll_seconds=2,
            storage_refresh=storage_refresh,
            clock=lambda: current_time,
        )

        assert await runner.run_once() == 0
        assert await runner.run_once() == 0
        assert refresh_calls == []
        assert claim_calls == []
        assert len(heartbeat_calls) == 1
        current_time += timedelta(seconds=15)
        assert await runner.run_once() == 0
        assert len(heartbeat_calls) == 2

        events: list[str] = []
        await repository.enqueue_job(
            {
                "type": "contract-job",
                "payload": {},
                "available_at": datetime.now(UTC) - timedelta(seconds=1),
                "idempotency_key": "contract-job-1",
            }
        )

        async def successful_handler(_: Mapping[str, Any]) -> None:
            events.append("execute")

        runner._handlers["contract-job"] = successful_handler
        refresh_calls.clear()
        current_time += timedelta(seconds=1)
        original_refresh = storage_refresh

        async def ordered_refresh() -> None:
            events.append("refresh")
            await original_refresh()

        runner.storage_refresh = ordered_refresh
        original_claim = repository.claim_jobs

        async def ordered_claim(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            events.append("claim")
            claim_calls.append("claim")
            return await original_claim(*args, **kwargs)

        monkeypatch.setattr(repository, "claim_jobs", ordered_claim)
        assert await runner.run_once() == 1
        assert events[:3] == ["refresh", "claim", "execute"]
        assert [item["active_count"] for item in heartbeat_calls[-3:]] == [0, 1, 0]

        await repository.enqueue_job(
            {
                "type": "contract-job",
                "payload": {},
                "available_at": datetime.now(UTC) - timedelta(seconds=1),
                "idempotency_key": "contract-job-2",
            }
        )

        async def failing_refresh() -> None:
            raise RuntimeError("refresh failed")

        runner.storage_refresh = failing_refresh
        claimed_before = len(claim_calls)
        assert await runner.run_once() == 0
        assert len(claim_calls) == claimed_before
        queued = next(
            job for job in repository.jobs.values() if job["idempotency_key"] == "contract-job-2"
        )
        assert queued["status"] == "queued"

    asyncio.run(scenario())


def test_notification_dispatcher_checks_outbox_before_claiming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        repository = InMemoryArtifactRepository()
        settings = load_settings({"EMAIL_PROVIDER": "disabled"})
        dispatcher = ArtifactNotificationDispatcher(
            repository=repository,
            store=object(),
            settings=settings,
            worker_id="notification-idle-worker",
            lease_seconds=60,
        )
        claim_calls = 0
        delivered: list[str] = []
        original_claim = repository.claim_outbox

        async def recorded_claim(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            nonlocal claim_calls
            claim_calls += 1
            return await original_claim(*args, **kwargs)

        async def record_delivery(event: dict[str, Any]) -> None:
            delivered.append(str(event["id"]))

        monkeypatch.setattr(repository, "claim_outbox", recorded_claim)
        monkeypatch.setattr(dispatcher, "_deliver", record_delivery)
        assert await dispatcher.run_once() == 0
        assert claim_calls == 0

        queued = await repository.enqueue_outbox(
            {
                "event_type": "artifact_pending_review",
                "aggregate_type": "artifact",
                "aggregate_id": "artifact-queued",
                "payload": {},
                "dedupe_key": "notification-queued",
            }
        )
        assert await dispatcher.run_once() == 1
        assert delivered == [queued["id"]]
        assert claim_calls == 1

        expired = await repository.enqueue_outbox(
            {
                "event_type": "artifact_pending_review",
                "aggregate_type": "artifact",
                "aggregate_id": "artifact-expired",
                "payload": {},
                "dedupe_key": "notification-expired",
            }
        )
        repository.outbox[expired["id"]].update(
            status="running",
            attempts=1,
            lease_expires_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
        )
        assert await dispatcher.run_once() == 1
        assert delivered == [queued["id"], expired["id"]]
        assert claim_calls == 2

    asyncio.run(scenario())


def test_heartbeat_retention_prunes_only_in_hourly_maintenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        repository = InMemoryArtifactRepository()
        now = datetime.now(UTC)
        stale_key = ("artifact_worker", "stale-worker")
        await repository.upsert_review_worker_heartbeat(
            worker_kind=stale_key[0],
            worker_id=stale_key[1],
            components={"artifact_worker": {"ready": True}},
            ttl_seconds=30,
            capacity=1,
            active_count=0,
        )
        repository.worker_heartbeats[stale_key]["expires_at"] = (
            now - timedelta(days=8)
        ).isoformat()
        await repository.upsert_review_worker_heartbeat(
            worker_kind="artifact_worker",
            worker_id="live-worker",
            components={"artifact_worker": {"ready": True}},
            ttl_seconds=30,
            capacity=1,
            active_count=0,
        )
        assert stale_key in repository.worker_heartbeats
        assert await repository.prune_expired_review_worker_heartbeats(now - timedelta(days=7)) == 1
        assert stale_key not in repository.worker_heartbeats

        current_time = now
        prune_calls: list[datetime] = []
        original_prune = repository.prune_expired_review_worker_heartbeats

        async def recorded_prune(older_than: datetime) -> int:
            prune_calls.append(older_than)
            return await original_prune(older_than)

        monkeypatch.setattr(repository, "prune_expired_review_worker_heartbeats", recorded_prune)
        runner = ArtifactJobRunner(
            repository=repository,
            storage=cast(ArtifactStorage, object()),
            prechecker=cast(ArchivePrechecker, object()),
            worker_id="heartbeat-maintenance-worker",
            lease_seconds=60,
            poll_seconds=2,
            clock=lambda: current_time,
        )
        await runner.run_once()
        await runner.run_once()
        assert len(prune_calls) == 1
        current_time += timedelta(hours=1)
        await runner.run_once()
        assert len(prune_calls) == 2

    asyncio.run(scenario())


def test_running_outbox_without_lease_is_not_pending_or_claimable() -> None:
    async def scenario() -> None:
        repository = InMemoryArtifactRepository()
        event = await repository.enqueue_outbox(
            {
                "event_type": "artifact_pending_review",
                "aggregate_type": "artifact",
                "aggregate_id": "artifact-null-lease",
                "payload": {},
                "dedupe_key": "notification-null-lease",
            }
        )
        repository.outbox[event["id"]].update(
            status="running",
            attempts=1,
            lease_expires_at=None,
        )

        assert await repository.has_pending_outbox() is False
        assert await repository.claim_outbox("null-lease-worker", 1, 60) == []

    asyncio.run(scenario())


def test_run_forever_throttles_idle_external_reconcile_scans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        repository = InMemoryArtifactRepository()
        start = datetime.now(UTC)
        current_time = start
        scan_times: list[datetime | None] = []
        wait_calls = 0
        original_list_due = repository.list_due_external_review_requests

        async def recorded_list_due(
            *, now: datetime | None = None, limit: int = 20
        ) -> list[dict[str, Any]]:
            scan_times.append(now)
            return await original_list_due(now=now, limit=limit)

        async def immediate_wait_for(awaitable: Any, timeout: float) -> None:
            nonlocal current_time, wait_calls
            del timeout
            if hasattr(awaitable, "close"):
                awaitable.close()
            wait_calls += 1
            current_time += timedelta(seconds=2)
            if wait_calls == 6:
                runner.stop()

        monkeypatch.setattr(repository, "list_due_external_review_requests", recorded_list_due)
        runner = ArtifactJobRunner(
            repository=repository,
            storage=cast(ArtifactStorage, object()),
            prechecker=cast(ArchivePrechecker, object()),
            worker_id="reconcile-idle-worker",
            lease_seconds=60,
            poll_seconds=2,
            clock=lambda: current_time,
        )
        monkeypatch.setattr(jobs_module.asyncio, "wait_for", immediate_wait_for)
        await runner.run_forever()

        assert wait_calls == 6
        assert scan_times == [start, start + timedelta(seconds=10)]

    asyncio.run(scenario())
