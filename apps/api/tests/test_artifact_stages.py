from __future__ import annotations

import asyncio
import json
import logging
import operator
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.artifacts.archive import ArchivePrechecker
from app.artifacts.external_review import ExternalReviewClient
from app.artifacts.jobs import ArtifactJobRunner, JobExecutionError
from app.artifacts.models import JobType
from app.artifacts.repository import ArtifactRepository, InMemoryArtifactRepository
from app.artifacts.stages import (
    DiffGraphStage,
    PrecheckStage,
    ReviewStage,
    RoutingStage,
    StageContext,
    StageOutcome,
    StageOutcomeKind,
)
from app.artifacts.storage import ArtifactStorage
from app.config import load_settings

pytestmark = pytest.mark.unit


class _RecordingRepository:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        return {
            "id": artifact_id,
            "plugin_id": "astrbot_plugin_demo",
            "submitted_by": "owner-1",
            "review_status": "scanning",
            "policy_version_id": None,
        }

    async def get_review_policy(self, policy_id: str) -> dict[str, Any] | None:
        return None

    async def enqueue_outbox(self, event: Mapping[str, Any]) -> dict[str, Any]:
        saved = dict(event)
        self.events.append(saved)
        return saved


class _OutcomeStage:
    job_type = "contract_stage"

    def __init__(self, outcome: StageOutcome, *, job_type: str = "contract_stage") -> None:
        self.outcome = outcome
        self.job_type = job_type

    async def execute(self, context: StageContext) -> StageOutcome:
        return self.outcome


def test_stage_outcome_has_explicit_job_semantics_and_immutable_evidence() -> None:
    completed = StageOutcome.completed(
        "done",
        coverage={"files": ["main.py"]},
        details={"nested": {"value": 1}},
    )
    blocked = StageOutcome.blocked("malware_found", "blocked")
    degraded = StageOutcome.degraded("scanner_unavailable", "degraded")
    retryable = StageOutcome.retryable_failure("storage_unavailable", "retry later")
    terminal = StageOutcome.terminal_failure("schema_invalid", "stop")

    assert completed.kind == StageOutcomeKind.COMPLETED
    assert completed.completes_job is True
    assert blocked.completes_job is True
    assert degraded.completes_job is True
    assert retryable.completes_job is False
    assert retryable.retryable is True
    assert terminal.completes_job is False
    assert terminal.retryable is False
    assert completed.coverage["files"] == ("main.py",)
    with pytest.raises(TypeError):
        operator.setitem(completed.details["nested"], "value", 2)
    with pytest.raises(ValueError, match="summary"):
        StageOutcome.completed("  ")
    with pytest.raises(ValueError, match="error code"):
        StageOutcome(StageOutcomeKind.BLOCKED, "blocked")


def test_stage_context_is_a_deep_snapshot_and_emits_bounded_identity_event() -> None:
    async def scenario() -> tuple[StageContext, _RecordingRepository]:
        repository = _RecordingRepository()
        job = {"id": "job-1", "type": "precheck", "attempts": 2, "payload": {"ref": "a"}}
        artifact = {
            "id": "artifact-1",
            "plugin_id": "astrbot_plugin_demo",
            "submitted_by": "owner-1",
            "metadata": {"tags": ["tool"]},
        }
        policy = {"id": "policy-1", "policy": {"required_stages": ["static"]}}
        tool = object()
        context = StageContext.create(
            job=job,
            artifact=artifact,
            policy=policy,
            repository=cast(ArtifactRepository, repository),
            storage=cast(ArtifactStorage, object()),
            tools={"probe": tool},
            logger=logging.getLogger("test-stage"),
        )

        job["payload"]["ref"] = "changed"
        artifact["metadata"]["tags"].append("changed")
        policy["policy"]["required_stages"].append("runtime")

        assert context.job["payload"]["ref"] == "a"
        assert context.artifact["metadata"]["tags"] == ("tool",)
        assert context.policy is not None
        assert context.policy["policy"]["required_stages"] == ("static",)
        assert context.require_tool("probe", object) is tool
        assert context.attempt == 2
        with pytest.raises(TypeError):
            operator.setitem(context.artifact["metadata"], "name", "changed")
        with pytest.raises(RuntimeError, match="missing"):
            context.require_tool("missing", object)

        await context.emit_status("artifact_stage_completed", "stage-completed", {"code": "ok"})
        return context, repository

    context, repository = asyncio.run(scenario())

    assert context.log_context == {
        "artifact_id": "artifact-1",
        "job_id": "job-1",
        "job_type": "precheck",
    }
    assert repository.events == [
        {
            "event_type": "artifact_stage_completed",
            "aggregate_type": "artifact",
            "aggregate_id": "artifact-1",
            "recipient_user_id": "owner-1",
            "payload": {
                "artifact_id": "artifact-1",
                "plugin_id": "astrbot_plugin_demo",
                "code": "ok",
            },
            "dedupe_key": "artifact:artifact-1:stage-completed",
        }
    ]


@pytest.mark.parametrize(
    ("outcome", "expected_retryable"),
    [
        (StageOutcome.retryable_failure("temporary", "retry"), True),
        (StageOutcome.terminal_failure("invalid", "stop"), False),
    ],
)
def test_runner_translates_failed_stage_outcomes(
    outcome: StageOutcome,
    expected_retryable: bool,
) -> None:
    async def scenario() -> JobExecutionError:
        repository = _RecordingRepository()
        stage = _OutcomeStage(outcome)
        assert isinstance(stage, ReviewStage)
        runner = ArtifactJobRunner(
            repository=cast(ArtifactRepository, repository),
            storage=cast(ArtifactStorage, object()),
            prechecker=cast(ArchivePrechecker, object()),
            worker_id="stage-contract-worker",
            lease_seconds=60,
            poll_seconds=1,
            review_stages={stage.job_type: stage},
        )
        with pytest.raises(JobExecutionError) as caught:
            await runner._run_review_stage(
                {"id": "job-1", "artifact_id": "artifact-1", "type": stage.job_type}
            )
        return caught.value

    error = asyncio.run(scenario())

    assert error.code == outcome.error_code
    assert error.retryable is expected_retryable


@pytest.mark.parametrize(
    "outcome",
    [
        StageOutcome.completed("done"),
        StageOutcome.blocked("risk", "blocked"),
        StageOutcome.degraded("tool_unknown", "manual review required"),
    ],
)
def test_runner_completes_handled_stage_outcomes(outcome: StageOutcome) -> None:
    async def scenario() -> None:
        repository = _RecordingRepository()
        stage = _OutcomeStage(outcome)
        runner = ArtifactJobRunner(
            repository=cast(ArtifactRepository, repository),
            storage=cast(ArtifactStorage, object()),
            prechecker=cast(ArchivePrechecker, object()),
            worker_id="stage-contract-worker",
            lease_seconds=60,
            poll_seconds=1,
            review_stages={stage.job_type: stage},
        )
        await runner._run_review_stage(
            {"id": "job-1", "artifact_id": "artifact-1", "type": stage.job_type}
        )

    asyncio.run(scenario())


def test_runner_emits_bounded_alert_only_for_degraded_diff_graph() -> None:
    async def scenario(job_type: str, outcome: StageOutcome) -> list[dict[str, Any]]:
        repository = _RecordingRepository()
        stage = _OutcomeStage(outcome, job_type=job_type)
        runner = ArtifactJobRunner(
            repository=cast(ArtifactRepository, repository),
            storage=cast(ArtifactStorage, object()),
            prechecker=cast(ArchivePrechecker, object()),
            worker_id="stage-contract-worker",
            lease_seconds=60,
            poll_seconds=1,
            review_stages={stage.job_type: stage},
        )
        await runner._run_review_stage(
            {"id": "job-alert-1", "artifact_id": "artifact-1", "type": stage.job_type}
        )
        return repository.events

    degraded_events = asyncio.run(
        scenario(
            JobType.DIFF_GRAPH.value,
            StageOutcome.degraded("diff_base_missing", "private diff detail"),
        )
    )
    assert len(degraded_events) == 1
    assert degraded_events[0]["event_type"] == "artifact_review_tool_degraded"
    assert degraded_events[0]["recipient_user_id"] is None
    assert degraded_events[0]["payload"] == {
        "artifact_id": "artifact-1",
        "plugin_id": "astrbot_plugin_demo",
        "stage": JobType.DIFF_GRAPH.value,
        "outcome": "degraded",
        "code": "diff_base_missing",
    }
    assert "private" not in str(degraded_events[0])

    assert asyncio.run(scenario(JobType.DIFF_GRAPH.value, StageOutcome.completed("ok"))) == []
    assert (
        asyncio.run(
            scenario(
                JobType.ROUTE_REVIEW.value,
                StageOutcome.degraded("route_note", "degraded"),
            )
        )
        == []
    )


def test_current_main_site_stages_enforce_state_and_policy_boundaries() -> None:
    async def scenario() -> tuple[StageOutcome, StageOutcome, StageOutcome, StageOutcome]:
        repository = InMemoryArtifactRepository()
        artifact = await repository.create_artifact(
            {
                "plugin_id": "astrbot_plugin_demo",
                "source_type": "upload",
                "source_repo": "https://github.com/alice/astrbot_plugin_demo",
                "archive_sha256": "a" * 64,
                "size_bytes": 100,
                "quarantine_key": "q.zip",
            }
        )
        await repository.transition_review_status(artifact["id"], "prechecking")

        precheck_missing_policy = await PrecheckStage().execute(
            StageContext.create(
                job={"id": "j-pre", "type": JobType.PRECHECK.value, "artifact_id": artifact["id"]},
                artifact=artifact,
                policy=None,
                repository=repository,
                storage=cast(ArtifactStorage, object()),
                tools={},
                logger=logging.getLogger("test-stage"),
            )
        )

        scanning = await repository.transition_review_status(artifact["id"], "scanning")
        assert scanning is not None
        scanning["policy_version_id"] = "p1"
        diff_policy_conflict = await DiffGraphStage().execute(
            StageContext.create(
                job={
                    "id": "j-diff-conflict",
                    "type": JobType.DIFF_GRAPH.value,
                    "artifact_id": artifact["id"],
                    "policy_version_id": "p2",
                    "payload": {"stage": "diff"},
                },
                artifact=scanning,
                policy={"id": "p2", "policy": {}},
                repository=repository,
                storage=cast(ArtifactStorage, object()),
                tools={},
                logger=logging.getLogger("test-stage"),
            )
        )
        diff_unsupported = await DiffGraphStage().execute(
            StageContext.create(
                job={
                    "id": "j-diff",
                    "type": JobType.DIFF_GRAPH.value,
                    "artifact_id": artifact["id"],
                    "policy_version_id": "p1",
                    "payload": {"stage": "import_graph"},
                },
                artifact=scanning,
                policy={"id": "p1", "policy": {}},
                repository=repository,
                storage=cast(ArtifactStorage, object()),
                tools={},
                logger=logging.getLogger("test-stage"),
            )
        )

        routing_missing_policy = await RoutingStage().execute(
            StageContext.create(
                job={
                    "id": "j-route",
                    "type": JobType.ROUTE_REVIEW.value,
                    "artifact_id": artifact["id"],
                },
                artifact=scanning,
                policy=None,
                repository=repository,
                storage=cast(ArtifactStorage, object()),
                tools={},
                logger=logging.getLogger("test-stage"),
            )
        )
        return (
            precheck_missing_policy,
            diff_policy_conflict,
            diff_unsupported,
            routing_missing_policy,
        )

    precheck_out, diff_conflict_out, diff_out, routing_out = asyncio.run(scenario())

    assert precheck_out.kind is StageOutcomeKind.TERMINAL_FAILURE
    assert precheck_out.error_code == "review_policy_unavailable"
    assert diff_conflict_out.kind is StageOutcomeKind.TERMINAL_FAILURE
    assert diff_conflict_out.error_code == "artifact_policy_snapshot_conflict"
    assert diff_out.kind is StageOutcomeKind.TERMINAL_FAILURE
    assert diff_out.error_code == "diff_graph_stage_unsupported"
    assert routing_out.kind is StageOutcomeKind.TERMINAL_FAILURE
    assert routing_out.error_code == "review_policy_unavailable"


def test_external_review_dispatch_and_reconcile_boundaries() -> None:
    market_pem = (
        Ed25519PrivateKey.generate()
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode("utf-8")
    )
    peer_pub_pem = (
        Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )
    ext_settings = load_settings(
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

    async def scenario() -> tuple[JobExecutionError, dict[str, Any], dict[str, Any]]:
        repository = InMemoryArtifactRepository()
        artifact = await repository.create_artifact(
            {
                "plugin_id": "astrbot_plugin_demo",
                "source_type": "upload",
                "source_repo": "https://github.com/alice/astrbot_plugin_demo",
                "archive_sha256": "a" * 64,
                "size_bytes": 100,
                "quarantine_key": "q.zip",
            }
        )
        await repository.transition_review_status(artifact["id"], "prechecking")
        await repository.transition_review_status(artifact["id"], "scanning")
        now = datetime.now(UTC)

        # Missing request_id fails dispatch non-retryably.
        runner = ArtifactJobRunner(
            repository=repository,
            storage=cast(ArtifactStorage, object()),
            prechecker=cast(ArchivePrechecker, object()),
            worker_id="ext-boundary-worker",
            lease_seconds=60,
            poll_seconds=1,
            external_review_settings=ext_settings,
        )
        with pytest.raises(JobExecutionError) as missing_err:
            await runner._run_external_review_dispatch({"id": "j-missing", "payload": {}})

        # 429 rate_limited updates next_reconcile_at and raises retryable JobExecutionError with delay.
        await repository.create_external_review_request(
            {
                "request_id": "xrv_rate",
                "artifact_id": artifact["id"],
                "attempt": 1,
                "reviewer_id": "reviewer-lab-1",
                "policy_version_id": "policy-1",
                "source_snapshot": {"archive_sha256": "a" * 64},
                "target_snapshot": {},
                "request_body": b"{}",
                "request_sha256": "b" * 64,
                "queue_deadline_at": now + timedelta(minutes=30),
                "deadline_at": now + timedelta(minutes=35),
            }
        )
        rate_client = ExternalReviewClient(
            ext_settings,
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    429,
                    headers={"Retry-After": "42"},
                    json={"error_code": "rate_limited", "message": "queue busy"},
                )
            ),
        )
        rate_runner = ArtifactJobRunner(
            repository=repository,
            storage=cast(ArtifactStorage, object()),
            prechecker=cast(ArchivePrechecker, object()),
            worker_id="ext-rate-worker",
            lease_seconds=60,
            poll_seconds=1,
            external_review_settings=ext_settings,
            external_review_client=rate_client,
        )
        with pytest.raises(JobExecutionError) as rate_err:
            await rate_runner._run_external_review_dispatch(
                {"id": "j-rate", "payload": {"request_id": "xrv_rate"}, "attempts": 1}
            )
        assert rate_err.value.retryable is True
        assert rate_err.value.retry_delay_seconds == 42
        rate_row = await repository.get_external_review_request("xrv_rate")
        assert rate_row is not None and rate_row["next_reconcile_at"] is not None

        # Reconcile 404 after dispatch was queued closes request as external_review_timeout and enqueues routing.
        await repository.update_external_review_request(
            "xrv_rate",
            expected_state="active",
            fields={"phase": "queued", "next_reconcile_at": now - timedelta(seconds=1)},
        )
        reconcile_client = ExternalReviewClient(
            ext_settings,
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    404, json={"error_code": "not_found", "message": "gone"}
                )
            ),
        )
        reconcile_runner = ArtifactJobRunner(
            repository=repository,
            storage=cast(ArtifactStorage, object()),
            prechecker=cast(ArchivePrechecker, object()),
            worker_id="ext-reconcile-worker",
            lease_seconds=60,
            poll_seconds=1,
            external_review_settings=ext_settings,
            external_review_client=reconcile_client,
        )
        await reconcile_runner._run_external_review_reconcile(
            {"id": "j-reconcile", "payload": {"request_id": "xrv_rate"}}
        )
        closed_row = await repository.get_external_review_request("xrv_rate")
        assert closed_row is not None
        await rate_client.close()
        await reconcile_client.close()
        return missing_err.value, rate_row, closed_row

    missing_err, rate_row, closed_row = asyncio.run(scenario())

    assert missing_err.code == "external_review_request_missing"
    assert missing_err.retryable is False
    assert rate_row["request_state"] == "active"
    assert closed_row["request_state"] == "terminal"
    assert closed_row["terminal_status"] == "external_review_timeout"
    assert closed_row["terminal_reason"] == "external_review_timeout"
