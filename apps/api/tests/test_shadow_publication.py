from __future__ import annotations

import asyncio

import pytest

from app.artifacts.archive import ArchivePrechecker
from app.artifacts.jobs import ArtifactJobRunner
from app.artifacts.metadata_runtime import SHADOW_STAGE, select_runtime
from app.artifacts.orchestration import ReviewOrchestrator, StageToolSnapshot
from app.artifacts.policy import MetadataRuntimePolicy, review_policy_sha256
from app.artifacts.runtime_dispatch import RuntimeDispatchController
from app.artifacts.static_scan import StaticScanner
from app.artifacts.storage import LocalArtifactStorage
from app.config import load_settings
from app.runtime_runner.queue import RunnerTerminalStatus, RuntimeRunnerQueue
from test_artifact_pipeline import byte_stream, plugin_zip
from test_artifact_repository import artifact_payload, make_repository
from test_dependency_stages import policy_payload
from test_metadata_runtime import DIGEST, INDEX


@pytest.mark.parametrize("already_dispatched", [False, True])
def test_manual_publish_does_not_wait_for_or_cancel_shadow(tmp_path, already_dispatched):
    async def scenario():
        repo, owner, plugin = make_repository()
        storage = LocalArtifactStorage(tmp_path, "https://cdn.example.test")
        config = MetadataRuntimePolicy(mode="shadow", astrbot="4.30.3", python="3.12")
        data = policy_payload()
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
        await repo.create_review_run(
            {
                "type": "precheck",
                "artifact_id": aid,
                "status": "succeeded",
                "raw_result": {
                    "metadata": metadata,
                    "runtime_selection": select_runtime(config, metadata, DIGEST, INDEX),
                },
            }
        )
        await repo.create_review_run({"type": "static", "artifact_id": aid, "status": "succeeded"})
        await ReviewOrchestrator(
            repo, tool_snapshots={"runtime": StageToolSnapshot("test")}
        ).reconcile(aid)
        runner = ArtifactJobRunner(
            repository=repo,
            storage=storage,
            prechecker=ArchivePrechecker(load_settings({}).artifacts),
            scanner=StaticScanner(),
            worker_id="worker",
            lease_seconds=60,
            poll_seconds=1,
            advanced_review_enabled=True,
            runtime_controller=RuntimeDispatchController(repo, storage),
            runtime_image_digest=DIGEST,
        )

        async def claim(kind, stage=None):
            return next(
                job
                for job in await repo.claim_jobs("worker", 10, 60)
                if job["type"] == kind and (not stage or job["stage_name"] == stage)
            )

        if already_dispatched:
            await runner._execute(await claim("runtime_dispatch", SHADOW_STAGE))
        args = dict(
            actor={"id": "admin", "role": "admin"},
            reason="人工核对",
            archive_sha256=stored.sha256,
            confirmed=True,
        )
        await repo.review_action(aid, action="manual_approve", idempotency_key="approve", **args)
        jobs = await repo.claim_jobs("worker", 10, 60)
        await runner._execute(next(j for j in jobs if j["type"] == "publish"))
        published = await repo.get_artifact(aid)
        assert published["publication_status"] == "published"
        assert (await storage.stat_published(published["published_key"])).sha256 == stored.sha256
        before = (
            await repo.list_review_decisions(aid),
            list(repo.outbox),
            published["review_coverage"],
        )
        if not already_dispatched:
            await runner._execute(next(j for j in jobs if j["stage_name"] == SHADOW_STAGE))
        queue = RuntimeRunnerQueue(repo, runner_id="probe")
        (work,) = await queue.claim(limit=1, lease_seconds=60)
        assert work.request.metadata_probe and work.request.target.astrbot_version == "4.16.0"
        await queue.complete_failure(
            work,
            status=RunnerTerminalStatus.FAILED,
            error_code="runtime_image_unavailable",
            error_message="unavailable",
        )
        collect = next((j for j in jobs if j["type"] == "runtime_collect"), None) or await claim(
            "runtime_collect", SHADOW_STAGE
        )
        await runner._execute(collect)
        assert repo.dispatches[work.dispatch_id]["collected_at"]
        assert repo.runs[work.run_id]["coverage"]["outcome"] == "degraded"
        assert await repo.list_findings(aid) == []
        after = await repo.get_artifact(aid)
        assert (after["review_status"], after["publication_status"]) == ("approved", "published")
        assert before == (
            await repo.list_review_decisions(aid),
            list(repo.outbox),
            after["review_coverage"],
        )
        assert (await storage.stat_published(after["published_key"])).sha256 == stored.sha256

    asyncio.run(scenario())
